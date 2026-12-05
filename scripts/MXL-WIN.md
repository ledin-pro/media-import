# Native Windows ASR qualification

Date: 2026-12-04. Windows 11 Pro build 26300, Ryzen 7 5700U (8 cores, 16
threads), AMD Radeon integrated graphics, driver 31.0.21925.1001. Native x64
CPython 3.12.16 and FFmpeg 8.1.2. The tests ran natively in PowerShell, on AC
power, without WSL. The reference host's GPU driver and power settings did not
change. The benchmarked runs used a Windows-port wheel built from the
pre-hardening port snapshot; they explicitly pinned GigaAM v3 RNNT CPU and did
not use a saved profile. See [Build and re-run provenance](#build-and-re-run-provenance)
for how that wheel differs from the integration candidate.

All numbers below come from public or synthetic fixtures. Any measurement that
used the private meeting recording is kept only in local qualification
artifacts and is deliberately not published here; see
[Private baseline (local only)](#private-baseline-local-only).

## Setup findings

- PyTorch 2.15.0+cpu failed with `WinError 126` until the official Microsoft
  Visual C++ x64 Redistributable 14.44.35211 was installed. CUDA availability was
  `False` after a successful PyTorch import.
- Docling 2.121.0's video extra depends on `webrtcvad==2.0.10` through
  `resemblyzer==0.1.4`. MSVC 14.44.35207 and Windows SDK 26100 built the wheel
  without changing the system `PATH`. `setuptools==81.0.0` provided the
  `pkg_resources` import used by `webrtcvad`. The new package drops the unused
  diarization extra that pulled in `webrtcvad`; the compiler was useful for
  diagnosing the old dependency graph. A new native venv installed the reviewed
  wheel and its 138 packages with no `webrtcvad`, `resemblyzer`, or `librosa`.
  `uv pip check` passed. The previously approved Microsoft runtime and Build
  Tools remain installed on the test host.
- The first clean public-clip imports, including model downloads, took 50.28 s
  for GigaAM v3 RNNT, 76.59 s for Whisper Small, and 216.05 s for Whisper Turbo.
  The input was 7.08 s. These are first-run costs, not throughput estimates.

## Native route checks

The reference-host source suite completed with 274 passed and one explicit
skip (the blocked upstream ebook OCR conversion). The macOS suite passed all
275 tests at that snapshot.

The reviewed wheel imported a synthetic MP4 with public Russian speech from an
absolute path containing Cyrillic and spaces, using both GigaAM and Docling
Whisper Small on CPU (`frame-mode=none`). Each run and separate `validate`
returned code 0. A separate `frame-mode=images` run exported a managed PNG and
validated clean. This checks frame extraction, not frame OCR. The profile
probe detected the AMD adapter and driver, reported no built-in GPU capability,
and confirmed a test CPU profile as fresh in an isolated profile directory.
An automatic import with no explicit overrides subsequently selected the test
`other` branch (`docling-native`, Whisper Small, CPU), as recorded in the
manifest. With `other` unset, a separate test fell back to default Whisper
when the language detector was uncertain. The `.txt` fixture also passed
`inspect`, dry run, import, validation, and resume through a `file://` URI with
spaces and Cyrillic. No production profile was saved.

The synthetic fixture routes also passed Windows `inspect`, dry run, confirmed
import, validation, and repeat for plain text, VTT, ZIP, and FB2 with the
`skip` image policy. The unpatched `pro-ledin-docling-ebook==0.2.0` OCR
checkpoint writer opens a parent directory through `os.open` for POSIX
`fsync`, which fails on native Windows. The importer now blocks that specific
policy before conversion; `skip` and `referenced` do not use that checkpoint.
The [public HTTPS audio fixture](https://raw.githubusercontent.com/ggml-org/whisper.cpp/d1be6fde11ac6e0407606b4e42fe72d34add8037/samples/jfk.wav)
passed all five stages using Docling Whisper Small with language `en`.
Docling rejected the loopback HTTP address; its URL policy remained unchanged.
The initial legacy Office preflight returned `MISSING_SOFFICE`; see the later
legacy Office qualification below. At that stage, image OCR
was blocked by missing Tesseract; scanned-PDF and sampled video frame OCR were
not qualified. A text-layer PDF passed all five stages after installing
PyMuPDF 2.2 in the test venv, without running a recognition model.
Run `python scripts/qualify_windows.py --help` to repeat the fixture checks.
For the external audio fixture, pass its URL with `--http-source`, then set
`--http-provider docling-native --http-model whisper_small --http-language en`.
The raw initial fixture summary predates the public HTTPS and text-PDF reruns.

## Modern Office qualification on `media-import` 0.4.0

On 2026-12-05, we installed the published `media-import` 0.4.0 release in a
fresh native Python 3.12.16 environment on `mxl-win` (Windows 11 x64). The
dependency check passed with Docling 2.121.0. DOCX, XLSX, and PPTX each passed
`inspect`, dry run, confirmed import, `validate`, and resume. For all three
synthetic fixtures we verified expected text and order, format-specific
structure, a managed PNG, and unchanged Markdown and image assets on resume.

The [modern Office helper](qualify_office_windows.py) disables the
Office fallback and removes `soffice` and `libreoffice` from the process `PATH`.
Docling handled all three formats without LibreOffice. This result covers the
published 0.4.0 release; we did not use the earlier 0.3.0 candidate run as
release evidence. Legacy `.doc`, `.xls`, and `.ppt` were outside this check.

## Legacy Office qualification on `media-import` 0.4.0

On 2026-12-05, DOC, XLS, and PPT passed all five import stages on native Windows
11 x64 with LibreOffice 26.8.3.1. The synthetic files were generated without
macros, and the check asserted expected text, supported structure, and reuse of
unchanged output. An administrative image supplied `soffice` on the child
process PATH. The registered LibreOffice installation list did not change, and
the harness did not create a default LibreOffice profile. Reproduce with the
[legacy Office helper](qualify_legacy_office_windows.py).

## Local OCR qualification on `media-import` 0.4.0

The final native Windows 11 x64 run passed inspect, dry run, import, validation,
and resume for a bilingual image, an image-only PDF with no text layer, and a
video imported with `--frame-mode text`. The test used local Tesseract 5.5.5
(`rus+eng`), PyMuPDF 2.2 for PDF preflight, and cached GigaAM v3 RNNT CPU for
speech. Each of the three expected video scenes had the matching Russian and
English frame text in the manifest and Markdown. Resume reused unchanged
output. No remote OCR service was used. This confirms these fixture routes,
not OCR accuracy on arbitrary content. See the [OCR runbook](QUALIFY-LOCAL-OCR.md).

## Built-in CPU model screen

One warmed, offline full import per candidate on the same 164.7 s concatenation
of the FLEURS subset. All three produced a complete manifest, nonempty speech,
and valid segment times. This screen rejects the slower Whisper candidates for
Russian on this host; it does not establish a default for other languages.

| Model | Wall | Audio min / wall min | WER |
| --- | ---: | ---: | ---: |
| GigaAM v3 RNNT | 77.27 s | 2.13 | 5.05% |
| Whisper Small | 94.88 s | 1.74 | 11.11% |
| Whisper Turbo | 231.90 s | 0.71 | 8.42% |

The CPU baseline also completed a warmed, offline import of a short private
speech sample. The private recording, its scratch copy, and all generated
outputs were removed; only redacted numbers remain, in local qualification
artifacts. No private transcript, WER, filename, or path appears in this
report or in the committed results.

## Radeon experiment

On 20 Russian FLEURS utterances, external Const-me Whisper 1.12.0 (D3D11)
produced valid timed output on 20/20 clips. The external whisper.cpp b5454 CPU
build produced valid timed output on 17/20. Both ran the same Whisper Small
weights. Compare only the 17 shared successful clips:

| Engine | Total wall | Audio min / wall min | WER |
| --- | ---: | ---: | ---: |
| whisper.cpp CPU | 136.27 s | 1.00 | 8.55% |
| Const-me D3D11 | 97.82 s | 1.39 | 15.81% |

D3D11 took 28.2% less wall time but added 7.26 percentage points of WER, above
the 2-point limit. The comparison changes runtime as well as device; it cannot
isolate GPU speedup. In a separate public-audio diagnostic, the engine selected
`AMD Radeon(TM) Graphics`, reported feature level 12.1, loaded 479 tensors into
GPU memory, and logged GPU tasks. The Windows GPU engine counter showed nonzero
activity for that process. This qualifies offload for the external executable,
not for `media-import`. Do not enable this route as an integrated profile.

### Reproduce the public data and external experiment

- [Google FLEURS](https://huggingface.co/datasets/google/fleurs) (`ru_ru/test`,
  CC BY 4.0, Google/Conneau et al.), revision
  `70bb2e84b976b7e960aa89f1c648e09c59f894dd`. Download `data/ru_ru/test.tsv` and
  `data/ru_ru/audio/test.tar.gz`. TSV SHA-256:
  `cd54f261220f49afbb4c128633a737eca4a22f6c0a8233d3cc891478d06676e6`.
- Run `python scripts/prepare_fleurs_ru.py test.tsv test.tar.gz clips`. The
  deterministic selection takes the first 20 distinct sentence IDs in TSV
  order with one 5–10 s recording per ID. The script verifies the audio archive
  digest and records the selected clips' hashes alongside their references.
- To reproduce the combined input and reference, concatenate the clips in the
  insertion order of `clips/references.json`, without added gaps. Use FFmpeg
  concat demuxing and convert the result to mono 16 kHz PCM S16LE (`-c:a
  pcm_s16le`). Join the selected `reference` strings with newlines. Use the
  combined pair for the built-in CPU test; the external comparison runs each
  WAV separately. Both WER calculations ignore case and punctuation. FLEURS
  is short read speech and is not an accuracy proxy for the private meeting.
- Use [whisper.cpp b5454 `whisper-bin-x64.zip`](https://github.com/ggml-org/whisper.cpp/releases/tag/b5454)
  and [Const-me Whisper 1.12.0 `cli.zip`](https://github.com/Const-me/Whisper/releases/tag/1.12.0).
  We measured archive SHA-256 `6ba69e3482d7826214f90a6a9c84ca07782aec1e1d0c6a7c30c994fd5d816ccb`
  and `baa9b70c824e50fe91f1858006a24b870b7637135659f17fc42beb1af57bd447`, respectively.
- Use [`ggml-small.bin`](https://huggingface.co/ggerganov/whisper.cpp/tree/5359861c739e955e79d9a303bcbc70fb988958b1)
  SHA-256 `1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b`.
- Run `python scripts/compare_windows_engines.py --help` for the CPU and GPU
  executable arguments, adapter name, clip and model paths. The script
  alternates run order, checks VTT/JSON, and reports paired-only statistics.
  Use `scripts/mxl_win_gpu_probe.ps1` for the separate GPU diagnostic on a
  public WAV. FLEURS supports WER and timestamp sanity checks, not alignment
  accuracy or long-form meeting quality claims.

## Vulkan experiment: same binary on CPU and Radeon

On 20 Russian FLEURS utterances, with three warm repetitions per device, CPU
wall time was **162.023 s** median (150.776–164.763), and Vulkan was **132.086 s**
(128.512–147.948). WER was **7.744%** on CPU and **7.071%** on Vulkan. A separate
profiled run selected the physical Radeon (`Vulkan0`) and logged 170 timed
inference operations; the same binary with `--no-gpu` showed CPU buffers and no
Vulkan operations. All six timed repetitions passed validation without profiling.

The **18.477%** wall-time reduction missed the predeclared **20%** threshold even
though WER improved by **0.673 percentage points**. This experiment does not
qualify full-import acceleration or propose a GPU integration. See the
[raw public summary](results/mxl-win-2026-12-05/vulkan-vs-cpu.json).

A separate experiment compares one pinned native `whisper.cpp` build's Vulkan
route against the same executable's CPU negative control (`--no-gpu`). The
[same-build experiment ticket](../.scratch/windows-vulkan-asr/issues/01-same-build-experiment.md)
has now run the full 20-utterance FLEURS comparison: 3/3 warm repetitions passed
on both devices with operation-level offload proven, CPU median **162.023 s**
vs Vulkan median **132.086 s** (an **18.477%** reduction), and WER 7.744% → 7.071%.
The reduction missed the predeclared 20% threshold, so the experiment did **not**
qualify full-import acceleration. Treat this as the closed result of the
same-build experiment, not an open gate; no integration, GPU default, profile
change, or release follows from it. The pinned build is v1.9.6, commit
`96ec4d9823e9d0211944172da35f9f29134af990`.

Both routes run the same weights and decode settings on the public FLEURS
`clips/` directory from
[Reproduce the public data](#reproduce-the-public-data-and-external-experiment).

Offload proof is operation-level, from the pinned ggml-vulkan timestamp-query
logger. A separate profiling phase sets `GGML_VK_PERF_LOGGER=1` and
`GGML_VK_PERF_LOGGER_FREQUENCY=1`, and requires all of:

- `whisper_backend_init_gpu: using Vulkan0 backend` and `use gpu    = 1`;
- `Vulkan0` model buffers (`whisper_model_load:      Vulkan0 total size = ...`);
- the selected `VulkanN` mapped to the expected physical AMD Radeon, from
  `ggml_vulkan: N = <device> (<driver>) | ...`. Upstream logs that line at DEBUG
  level, so if it is absent the adapter mapping fails closed;
- a `Vulkan Timings:` block containing a real inference operation such as
  `MUL_MAT ... us = ...` with nonzero time.

Enumeration, backend selection, or a model upload alone is not offload proof.
The same profiling environment on the same executable with `--no-gpu` must show
`use gpu    = 0`, `CPU` buffers, no `VulkanN` backend selection, and no
`Vulkan Timings:` operations.

Timed runs then alternate device order for three warm repetitions per device on
the same clips, with profiling variables removed. After each timed run the
harness confirms the device route from INFO-level facts only
(`use gpu`, `using VulkanN backend`, `VulkanN` buffers), so a silent CPU
fallback fails the gate. If any `Vulkan Timings:` output appears in a timed run,
instrumentation leaked and the gate fails closed. FLEURS clips are short, so a
first-run Vulkan pipeline compile can dominate a single clip; that is a measured
risk, not an offload claim.

Report medians, ranges, and failed runs. The harness recommends full-import
qualification only when Vulkan cuts median wall time by at least 20%, raises WER
by no more than 2 percentage points, operation-level offload is proven, and the
CPU control is clean. Otherwise it reports an exact blocker. It does not claim
that every operation or 100% of inference ran on the GPU.

`scripts/compare_vulkan_asr.py --help` lists the arguments;
`scripts/test_compare_vulkan_asr.py` covers the logic with a fake engine that
emits the exact pinned log formats, and no hardware. Run the self-tests before
the experiment; the build and host procedure stay with the main session.

See [raw numeric results and dependency versions](results/mxl-win-2026-12-04/)
and [the benchmark runner](README.md) for a full-import measurement. Use
`mxl_win_cpu_candidates.json` for the short model screen and
`mxl_win_cpu_baseline.json` for three warm repeats of the selected baseline.
Keep private recordings and their outputs in a dedicated temporary directory
and retain only the redacted summary.

## Private baseline (local only)

The reference host also ran a warmed, offline GigaAM v3 RNNT CPU baseline over
the private meeting recording, with a warm model cache and fresh corpus and
conversion caches per run. Its numeric results, cleanup evidence, and any
redacted summaries stay in the local qualification artifacts by design and are
not published here. The temporary source copy was removed, the
generated outputs and cached conversions were deleted, and the original
recording was not modified; the staging directory was verified absent.

This repository publishes only public-fixture and synthetic-fixture evidence.
The private baseline never feeds the public route matrix, WER, or gate claims.

## Build and re-run provenance

The numbers on this page were not all produced by one identical build, so treat
them as host- and build-specific observations rather than a single release
acceptance run:

- The public FLEURS CPU screen and the external D3D11/CPU comparison used the
  fixed inputs described above and the external executables listed above. They
  measure candidate engines, not a specific `media-import` wheel.
- The three timed runs and the native route checks used a Windows-port wheel
  built from the pre-hardening port snapshot (`7ca7a69`) described in the spec.
  The integration candidate on this branch adds profile hardening and other
  changes. On 2026-12-05, the reference host installed the reviewed wheel
  (`44e4b8c`, included in `ac64a7d`) with published dependencies into a fresh
  native Python 3.12.16 environment. Dependency checks, all 10 skill files,
  idempotent reinstall, and read-only discovery followed by isolated profile
  save/check passed. All five stages passed for local audio, video, text,
  VTT, ZIP, FB2 (`skip`), a file URI, and public HTTPS audio. The private
  performance measurements were not repeated or attributed to the new wheel.
- The `results/mxl-win-2026-12-04/` JSON files record which run produced them;
  the native fixture summary predates the optional-dependency and public HTTPS
  reruns, and `targeted-fixture-stages.json` holds the later public HTTPS and
  text-PDF reruns. Where a file's `source` or route set differs, prefer the
  later targeted rerun for that route.
- Common environment for the public runs: Windows 11 x64, CPython 3.12.16, and
  FFmpeg 8.1.2 as noted at the top. Dependency pins captured with the screen are
  in [`results/mxl-win-2026-12-04/dependency-versions.txt`](results/mxl-win-2026-12-04/dependency-versions.txt).

To regenerate comparable public figures on any host, follow
[Reproduce the public data and external experiment](#reproduce-the-public-data-and-external-experiment)
for the input and executables, then from the repository root run the harness
self-tests and a smoke run before any timed comparison (substitute Windows
paths and your own prewarmed cache location):

```bash
# 1. Self-tests: no models, no network, no private media.
python scripts/test_benchmark_asr.py
python scripts/test_qualify_windows.py

# 2. Smoke the full-import harness on the public combined input (one run per
#    candidate; no gates are claimed). Uses the pinned FLEURS revision above.
python scripts/benchmark_asr.py --smoke \
  --manifest scripts/mxl_win_cpu_candidates.json \
  --audio ./clips/combined.wav \
  --reference-text ./clips/combined-reference.txt \
  --model-cache-dir ~/.cache/hf-prewarmed \
  --media-import <path-to-media-import> \
  --summary-out ./smoke-summary.json

# 3. Three warm repeats of the selected baseline once the smoke is clean.
python scripts/benchmark_asr.py \
  --manifest scripts/mxl_win_cpu_baseline.json \
  --audio ./clips/combined.wav \
  --repetitions 3 \
  --model-cache-dir ~/.cache/hf-prewarmed \
  --media-import <path-to-media-import> \
  --summary-out ./baseline-summary.json

# 4. Synthetic route qualification (public/synthetic fixtures only).
python scripts/qualify_windows.py --help
```

`benchmark_asr.py` writes only redacted metrics; it never records source paths,
file names, or transcript text in the summary. Substitute the combined public
input, reference, and cache paths for your host. The committed
`results/mxl-win-2026-12-04/` files are the redacted outputs of the reference
host's public runs, so a fresh run should match their shape, not their exact
timings.
