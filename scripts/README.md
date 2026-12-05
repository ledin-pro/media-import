# ASR benchmark runner

`scripts/benchmark_asr.py` is a standalone, standard-library-only harness for
comparing local transcription candidates in `media-import`. It measures wall
time, media-minutes-per-minute, and optional WER, while keeping private media
and transcripts out of its summary.

It is a measuring tool, not a decision. It exposes numbers and gate arithmetic;
it does not prove a GPU path is faster, and it never calls a remote API.

## What it does per run

For every `(candidate, repetition)` pair it:

1. Creates a fresh temporary output directory and a fresh conversion cache.
2. Points the Hugging Face cache at the shared, prewarmed model cache
   (`--huggingface-cache-dir`), so model weights are not re-downloaded.
3. Runs `media-import import <audio> ... --only media --confirmed --json` as an
   isolated subprocess with a bounded timeout and a scrubbed environment
   (all ambient `MEDIA_IMPORT_*`, credential-like variables removed).
4. Checks the exit code, then validates the generated `manifest.json`:
   schema, `created_at`/`updated_at` present and monotonic, inside the run
   window, one complete media item, output file present with valid
   `media-import` frontmatter.
5. Checks event timestamps: numeric, non-negative, `end >= start`, monotonic,
   and within media duration when known.
6. Checks the transcript is nonempty after one shared normalization, and,
   if a reference exists, computes WER against it with that same normalization.
7. Deletes the run directory immediately, keeping only redacted metrics.

All generated material lives under one `tempfile.TemporaryDirectory`, so normal
exit and exceptions both clean it up.

## Privacy model

The summary contains only:

- candidate names, their explicitly allowed flags, and allowed env values;
- numeric timings, ratios, word counts, WER, exit codes, booleans;
- generic labels (`shared`/`empty` model cache, cleanup method).

It never contains source paths, file names, transcript text, or model paths.
`--summary-out` writes the same redacted JSON. Child stdout/stderr is discarded
unless you pass `--passthrough` (a debug flag that can expose private content).

## Inputs

Everything can come from a JSON manifest, CLI flags, or a mix. CLI flags win.
Manifest paths are resolved from the current working directory; prefer absolute
paths for reproducible runs.

Manifest example:

```json
{
  "audio": "/absolute/path/to/fixed-input.mp3",
  "model_cache_dir": "/absolute/path/to/prewarmed-hf-cache",
  "repetitions": 3,
  "timeout_seconds": 1800,
  "baseline": "whisper-turbo-mlx",
  "min_transcript_words": 1,
  "min_wall_reduction_pct": 20,
  "max_wer_degradation_pp": 2,
  "reference_text": "/absolute/path/to/public-reference.txt",
  "candidates": [
    {
      "name": "whisper-turbo-mlx",
      "args": ["--transcription-provider", "docling-mlx"],
      "env": { "MEDIA_IMPORT_TRANSCRIPTION_MODEL": "whisper_turbo" }
    },
    {
      "name": "whisper-turbo-native",
      "args": ["--transcription-provider", "docling-native"],
      "env": { "MEDIA_IMPORT_TRANSCRIPTION_MODEL": "whisper_turbo" }
    }
  ]
}
```

Or explicit flags:

```bash
python scripts/benchmark_asr.py \
  --audio ./fixed-input.mp3 \
  --model-cache-dir ~/.cache/hf-prewarmed \
  --repetitions 3 \
  --timeout-seconds 1800 \
  --baseline base \
  --candidate-json '{"name":"base","args":["--transcription-provider","docling-mlx"]}' \
  --candidate-json '{"name":"gigaam","args":["--transcription-provider","gigaam"],"env":{"MEDIA_IMPORT_DOCLING_DEVICE":"cpu"}}'
```

Use the executable for the environment you are testing, for example
`--media-import .venv/bin/media-import` or a published `media-import`.

### Allowed candidate flags

The runner forwards only ASR-local flags, so it cannot be turned into a general
importer:

| Flag | Values |
| --- | --- |
| `--transcription-provider` | `auto`, `existing`, `docling-mlx`, `docling-native`, `gigaam`, `off` |
| `--transcription-policy` | `prefer-existing`, `missing`, `force` |
| `--frame-mode` | `none`, `text`, `text-and-images`, `images` |
| `--language` | a language token |

### Allowed candidate environment

| Variable | Values |
| --- | --- |
| `MEDIA_IMPORT_TRANSCRIPTION_PROVIDER` | same provider set |
| `MEDIA_IMPORT_TRANSCRIPTION_MODEL` | model token |
| `MEDIA_IMPORT_DOCLING_DEVICE` | device token |
| `MEDIA_IMPORT_TRANSCRIPTION_LANGUAGE` | language token |
| `MEDIA_IMPORT_TRANSCRIPTION_TIMEOUT_SECONDS` | positive integer |
| `MEDIA_IMPORT_LANGUAGE` | language token |

Any other key, any path-like value, and any credential-like name is rejected.

## Model cache

`--model-cache-dir` must exist and be nonempty: the harness refuses to benchmark
against a cold shared cache. Model sharing works differently per backend:

- **MLX Whisper (Apple Silicon)** reads `HF_HOME`/`HF_HUB_CACHE`, which
  `--huggingface-cache-dir` sets.
- **Native Whisper** uses `whisper.load_model(..., download_root=...)`, driven by
  `--docling-artifacts` / `MEDIA_IMPORT_DOCLING_ARTIFACTS_PATH`. Pass that
  prewarmed directory too when benchmarking `docling-native`.
- **GigaAM** resolves through the Hugging Face home as well.

Runs are offline by default (`HF_HUB_OFFLINE=1`, etc.). Only the cold-cache run
can fetch weights, and only with `--allow-model-download`.

### Separate cold-cache first run

`--cold-model-cache` makes repetition 1 use a fresh empty model directory while
later repetitions use the shared cache. The first run is reported on its own
(`first_run`) and excluded from `steady_state`, so model-load time is visible
without polluting steady-state medians.

## Measurements

- `wall_seconds`: process wall time for the run.
- `media_seconds`: `ffprobe` duration, or the manifest's max track end when
  `ffprobe` is unavailable. `media_seconds_source` records which was used.
- `media_minutes_per_minute`: media minutes processed per wall minute.
- `wall_seconds_per_media_minute`: its inverse.
- `transcript_words`, `transcript_chars`.
- `wer` / `wer_percent`: only with a reference.
- Per-candidate `steady_state` with median/min/max for wall time, throughput,
  WER, and word count.

`steady_state` excludes the first run only when `--cold-model-cache` is set.

## Reference scoring

WER uses one normalization for both reference and hypothesis: strip YAML
frontmatter, drop headings, remove `[time: ...]`, wikilinks, Markdown
images/links, and HTML tags, normalize apostrophes and Unicode, casefold, then
tokenize on Unicode word characters. Edit distance uses a bit-vector
Levenshtein implementation.

Two reference sources are supported and are mutually exclusive:

- `--reference-text FILE` (or manifest `reference_text`): a public reference
  transcript file.
- `--reference-output DIR` (or manifest `reference_output`): a separate,
  previously produced `media-import` output directory whose single complete
  media transcript is used as the reference.

Without a reference, WER and the WER gate are reported as `null` and marked
incomplete; the runner never guesses.

## Gates

The user's acceptance gates are: WER degradation `<= 2` percentage points,
wall-time reduction `>= 20%`, `3` repetitions, and a smoke run first.

The harness computes these with `--baseline NAME`:

- `repetitions_ok`: at least 3 *warm* steady-state runs for baseline and
  candidate (never in smoke mode). With `--cold-model-cache` the first run is a
  cold-cache run and is excluded, so ask for at least 4 repetitions; 3 total
  repetitions would leave only 2 warm runs and the gate stays incomplete.
- `wall_ok`: `(baseline_median_wall - candidate_median_wall) / baseline_median_wall * 100 >= 20`.
- `wer_ok`: `candidate_median_wer_pp - baseline_median_wer_pp <= 2`.
- `overall_pass`: all of the above with a reference present.

In `--smoke` mode there is one run per candidate and every gate is reported as
`null` with `smoke_only: true`; no gate is claimed. Run smoke first, then the
three-repetition comparison.

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | All runs valid; gates pass or were not requested |
| `1` | `--fail-on-gate` and a gate failed or was incomplete |
| `2` | At least one run was invalid, failed, or timed out |
| `3` | Invalid configuration or environment |

## Timeouts and cleanup

Each run has a bounded timeout. On expiry the harness kills the whole process
group (POSIX `SIGKILL` via `killpg`; Windows `taskkill /T /F`) and records a
`timeout_cleanup` label. A timeout therefore cannot silently leave a live child
process in normal cases.

Caveat, stated honestly: if a grandchild daemonizes into its own session or
escapes the process group (for example a detached model server), it can survive.
The harness reports `*_unconfirmed` when it cannot confirm the group died, but it
cannot guarantee cleanup of processes that deliberately leave the group. Treat a
`timeout_cleanup` of `unconfirmed` as a signal to check the host manually.

`benchmark_asr.py` and `qualify_windows.py` each carry a small process runner
instead of sharing one. Both are standalone, stdlib-only tools that run from a
scripts directory, and their runners differ where it matters: the qualification
runner captures child output and parses JSON, and adds `CREATE_NO_WINDOW` on
Windows, while the benchmark discards child output so transcripts never reach a
log. The shared part (process-group creation, tree kill, `taskkill` fallback) is
equivalent, so the duplication is a deliberate trade-off that keeps each tool
importable on its own, not a hidden divergence.

## Known limitations

- It measures one fixed input. WER on a single file is a weak signal; use a
  reference that represents the real material.
- It cannot verify which accelerator actually ran. `device_verified` is always
  `false`; a `docling-mlx` request that silently falls back is not detected here.
- Native Whisper and Docling cache locations differ; `--model-cache-dir` alone
  does not prewarm native Whisper, so pass `--docling-artifacts` for that path.
- Process-group cleanup cannot catch a grandchild that deliberately daemonizes
  into another session.

## Suggested workflow

1. Prepare one fixed local audio/video input and one public reference transcript.
2. Prewarm the shared model cache (and `--docling-artifacts` for native Whisper).
3. Smoke run: `--smoke`, one run per candidate, confirm the pipeline works.
4. Confirm the benchmark scope with the user.
5. Full run: `--repetitions 3`, optionally `--cold-model-cache`,
   `--baseline <baseline>`, `--fail-on-gate`.
6. Read `steady_state` medians and the `comparison` block; report measured
   values, not claims about GPU acceleration.

## Testing

`scripts/test_benchmark_asr.py` is a self-contained synthetic suite using a fake
`media-import` executable. It covers normalization, WER, candidate validation,
verification, timeout handling, smoke mode, gate arithmetic, failure
propagation, empty transcripts, and a check that no temp paths or file names
leak into the summary:

```bash
python scripts/test_benchmark_asr.py
```

`scripts/test_qualify_windows.py` tests the route qualification tool the same way:
synthetic fixtures, a fake executable, and no real models, network, or host
policy changes:

```bash
python scripts/test_qualify_windows.py
```

`scripts/qualify_office_windows.py` is the modern Office companion
(DOCX/XLSX/PPTX through Docling). It generates small, reproducible Office
fixtures with unique text markers, headings, a bullet list, a table and one
managed PNG image, then checks `inspect`, dry run, confirmed import, validation
and resume evidence in the manifest and Markdown. `soffice`/`libreoffice` are
removed from the child `PATH`, so a passing route proves there is no LibreOffice
prerequisite, and a non-`docling` conversion route fails the claim. Its
self-tests use the same fake-executable pattern:

```bash
python scripts/test_qualify_office_windows.py
```

The Office self-tests need `python-docx`, `python-pptx` and `openpyxl` only to
generate fixtures; without them the fixture-dependent checks skip and the
standard-library evidence checks still run.

`scripts/qualify_legacy_office_windows.py` qualifies legacy Office (DOC, XLS,
PPT). Legacy import has one external prerequisite — a working `soffice` — so the
helper builds small synthetic `.docx`/`.xlsx`/`.pptx` sources, converts them to
genuine binary `.doc`/`.xls`/`.ppt` fixtures with the LibreOffice already on the
machine, and only then runs the five stages. Every conversion uses a throwaway
profile (`-env:UserInstallation=…`) with `--headless`, so the default LibreOffice
profile and file associations are left untouched; the summary records whether
the default profile was created. It never installs anything.

Before a route runs, each fixture is checked with a standard-library Compound
File Binary scanner: it must be a real container, must contain the expected
module stream (`WordDocument`, `Workbook`, `PowerPoint Document`) and must not
contain a macro or embedded-object storage. The stages then verify
fixture-specific text, headings, a bullet list, a table, Russian text, clean
validation and an unchanged resume in the manifest and Markdown.

To qualify another host without generating fixtures there, emit them once and
copy the directory:

```bash
# On a machine with LibreOffice (genuine binaries, macro-free, reproducible):
python scripts/qualify_legacy_office_windows.py --emit-fixtures ./legacy-fixtures
# Then anywhere the fixtures are present:
python scripts/qualify_legacy_office_windows.py \
  --media-import media-import --fixtures-dir ./legacy-fixtures --run-root ./run
```

`--emit-fixtures` writes `fixtures.json` (sizes, SHA-256, module stream,
macro-free flag, LibreOffice version). Binaries are not committed; copy the
directory as-is. Fixture generation is the only step that needs `python-docx`,
`python-pptx` and `openpyxl`.

Run the legacy Office self-tests without LibreOffice:

```bash
python scripts/test_qualify_legacy_office_windows.py
```

The self-test suites use a POSIX fake `media-import` executable. CI runs
these suites on Linux and macOS (`harness`) and checks that the tools compile and
print help on native Windows (`harness-windows`). See the
[0.4.0 native Modern Office results](MXL-WIN.md#modern-office-qualification-on-media-import-040)
for the separate end-to-end Windows run. A full timed ASR run uses the reference
host's hardware, models, and FFmpeg and runs outside CI.

## Evidence in this repository

The committed [`results/`](results/) files are the reference host's redacted
outputs for public and synthetic fixtures; `MXL-WIN.md` explains what each run
measured and how the wheel/builds differ. Numbers derived from the private
meeting recording are intentionally not committed or published anywhere in this
repository; they remain only in local qualification artifacts. To reproduce the
public figures, see the commands in
[`MXL-WIN.md`](MXL-WIN.md#build-and-re-run-provenance).
