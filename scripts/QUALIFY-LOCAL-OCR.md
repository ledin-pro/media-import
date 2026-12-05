# Local OCR qualification on native Windows

`scripts/qualify_local_ocr_windows.py` is the approved local-OCR acceptance
helper (`spec.md` item 2): Tesseract with `rus` and `eng`, no external OCR
service, no host access and no system install. It generates synthetic fixtures,
drives the real `media-import`, and verifies evidence from the manifest and the
generated Markdown rather than trusting exit codes.

## What it proves

Three fixtures are staged in a Cyrillic directory name on purpose:

| Fixture | What is checked |
| --- | --- |
| `bilingual-image.png` | English + Russian phrase lines, in order, via the OCR route |
| `scanned-page.pdf` | Image-only page; text layer proven absent locally before import; the same bilingual checks |
| `timed-scenes.mp4` | standalone: 3 × 6 s scenes, static banner + per-scene text + audio, sampled and OCR'd directly (not an import) |
| `scenes-e2e.mp4` | end-to-end: 3 × 30 s scenes, static banner + per-scene text, imported by the real `media-import --frame-mode text` with GigaAM CPU and Tesseract |

For the image and PDF the helper runs `inspect`, `import --dry-run`,
`import --confirmed`, `validate` and `import --confirmed --resume`, then
requires:

- `conversion_route: ocr` in the manifest item (a Docling fallback fails);
- `ocr_engine: tesseract` and an `ocr_language` containing both `rus` and `eng`;
- no `vision_*` or `paddle_vl_*` endpoint in the manifest config;
- the exact expected phrases (normalized for case, `ё`→`е`, punctuation and
  whitespace) in the recorded order;
- a clean/warning `validate` result; and
- a resumed run recorded as `resumed` with an unchanged Markdown hash and
  unchanged phrases.

The scanned PDF is generated from a rendered page image using only a single
image `Do` operator — no font objects, no text-showing operators. Before import,
the helper runs a local text extractor (pypdfium2, PyMuPDF or `pdftotext`) and
refuses to proceed if any text is extracted, so phrases in the output can only
have come from OCR of the pixels.

### Standalone `video` route (not the acceptance route)

The `video` route is a direct frame-sampling check, not an import: it probes
duration/audio, samples each known scene midpoint with `ffmpeg` and Docling's
own scene sampler, OCRs those frames with the local `ocr` CLI, and requires the
static banner in every frame plus the scene phrases for each timestamp. Repeat
compares the frame-text signatures. **This is not counted as end-to-end
evidence**; it neither exercises `media-import --frame-mode text` nor
`--resume` on imported Markdown.

### End-to-end `video_e2e` route (the acceptance route)

`--only video_e2e` drives the real production import:
`inspect`, `import --dry-run`, `import --confirmed`, `validate` and
`import --confirmed --resume` for one 90 s, three-scene synthetic video built
from the same bilingual scenes. It needs real speech audio for ASR — either a
supplied public WAV (`--public-wav`, plus at least one `--speech-phrase` expected
in its transcript) **or** the helper's built-in Russian synthetic speech (the
default when `--public-wav` is omitted) — as well as `--media-import` and a
**prewarmed GigaAM CPU cache** (`--gigaam-cache`). Built-in speech is Russian
because GigaAM is Russian-only, so a non-Russian `--video-e2e-language` requires
a supplied public WAV. GigaAM loads weights from a direct URL, not the Hugging
Face hub, so the route checks the cache for
`v3_e2e_rnnt.ckpt` + `v3_e2e_rnnt_tokenizer.model` (under `docling-gigaam/` or
`hub/docling-gigaam/`) **before** staging and never downloads; an incomplete or
missing cache is a hard error. The child runs with `HF_HUB_OFFLINE=1`,
`TRANSFORMERS_OFFLINE=1`, `--asr-profile off`, `--frame-mode text`,
`--transcription-provider gigaam`, `--transcription-policy force`, and CPU
device.

It then requires, from the manifest and the generated Markdown:

- `transcription_provider`/`resolved_transcription_provider` = `gigaam`, CPU
  device, and `frame_mode: text`, `ocr_engine: tesseract`, `ocr_language`
  containing `rus` and `eng`, and no vision/Paddle endpoint;
- picture events produced by Docling's production scene sampler with
  `frames_with_text == number of picture events`, and **exactly one sampled
  frame per scene** (3 frames);
- each picture event's manifest `ocr` text contains the static EN+RU banner
  **and** the phrase pair of the scene its timestamp falls into, in scene order;
- the same phrases appear in the imported Markdown (per frame);
- a nonempty transcript containing at least one **expected speech phrase** —
  the phrases you declare with `--speech-phrase` for a supplied WAV, or the
  built-in Russian defaults for the helper's own synthetic speech (positive
  check, never a claim of exact ASR wording); and
- `validate` clean/warning and a resumed run recorded as `resumed` with an
  unchanged output hash.

Why 30 s scenes: the production sampler uses
`SimpleSceneChangeFrameSampler(cuts_per_minute=2.0)`, i.e. a ~30 s target
interval. With 30 s scenes it yields exactly one representative frame per scene;
shorter or longer scenes make it select only a subset (or add a frame), so the
fixture is designed to sample all three known scene phrases rather than an
arbitrary subset. When it does not, the route fails
`e2e_sampler_one_frame_per_scene` with a `sampled_frame_count_*` note rather than
silently passing on a subset.

### Speech source and expected phrases

The speech check is never silently weakened:

- **Supplied `--public-wav`** (any public speech, including FLEURS): you must
  pass at least one `--speech-phrase` — a phrase genuinely present in that
  audio's transcript. The route refuses to run (before creating the run dir)
  without it, because the built-in synthetic phrases are not assumed for
  external audio.
- **Built-in synthetic speech** (no `--public-wav`): the helper synthesizes
  Russian speech with the default expected phrases and chooses a matching TTS
  voice (Windows `System.Speech` culture, macOS `say` voice, or `espeak`
  language). A non-Russian `--video-e2e-language` without a public WAV is
  refused, since GigaAM is Russian-only. If no TTS engine exists the helper
  records `synthetic_tone` and does not claim speech recognition.

`--speech-phrase` is repeatable or comma-separated; matching uses the same
normalized phrase check as the visual text (case-fold, `ё`→`е`, punctuation and
whitespace).

## Invocation

```bash
# Image + scanned PDF + standalone sampler (no ASR):
python scripts/qualify_local_ocr_windows.py \
  --run-root ./ocr-run \
  --media-import .venv/bin/media-import \
  --tesseract-bin /path/to/tesseract/bin \
  --ffmpeg-bin /path/to/ffmpeg/bin \
  --only image,scanned_pdf,video

# End-to-end video acceptance with a supplied public WAV (real ASR):
# --speech-phrase is required and must occur in that audio's transcript.
python scripts/qualify_local_ocr_windows.py \
  --run-root ./ocr-e2e \
  --only video_e2e \
  --media-import .venv/bin/media-import \
  --tesseract-bin /path/to/tesseract/bin \
  --ffmpeg-bin /path/to/ffmpeg/bin \
  --gigaam-cache ~/.cache/huggingface \
  --public-wav ./public-speech.wav \
  --speech-phrase "expected words from the clip"

# End-to-end video acceptance with built-in synthetic Russian speech (local TTS):
python scripts/qualify_local_ocr_windows.py \
  --run-root ./ocr-e2e-synthetic \
  --only video_e2e \
  --media-import .venv/bin/media-import \
  --tesseract-bin /path/to/tesseract/bin \
  --ffmpeg-bin /path/to/ffmpeg/bin \
  --gigaam-cache ~/.cache/huggingface
```

Nothing is installed. Tesseract (`rus`+`eng` traineddata present) and
FFmpeg/FFprobe must be supplied on a process-local PATH via `--tesseract-bin` /
`--ffmpeg-bin`; the helper reports a dependency blocker instead of installing.
Select subsets with `--only image,scanned_pdf,video,video_e2e` (default is
image,scanned_pdf,video; video_e2e is opt-in); pass `--keep-artifacts` to
inspect fixtures and corpora (they may contain the fixture text). Exit codes
match `qualify_windows.py`: `0` pass, `1` dependency-blocked, `2` failed, `3`
invalid setup.

## Scope of a pass

A pass is evidence for these synthetic bilingual fixtures on the host that ran
it. It is not a general OCR accuracy claim, not a handwriting/photo/CJK claim,
not an ASR-quality claim, and not a support or release claim. The `video_e2e`
route *is* end-to-end evidence for the tested import path (GigaAM CPU +
Tesseract frame OCR + resume), but it still only claims these synthetic scenes,
public/synthetic speech, and the host that ran it. Support claims are updated
only in the separate acceptance record, after review.

## Self-test

```bash
python scripts/test_qualify_local_ocr_windows.py
```

The self-test is model-free and tool-free (no Tesseract, FFmpeg, Docling or
network): it drives a fake `media-import` and fake frame text. It proves the
checks accept correct bilingual output and reject output that a naive exit-code
check would accept: English-only text, empty OCR text, scene text from the wrong
timestamp, a missing static banner, a missing audio stream, a short video, a
Docling fallback route, an external OCR endpoint, a text-bearing PDF, and a
non-resumed repeat. For `video_e2e` the fake import additionally proves the
checks reject a wrong-scene order, a missing static banner, a sampled subset,
missing scene text in Markdown, a missing transcript, a non-GigaAM route, a
non-`text` frame mode, a non-tesseract engine, an external endpoint, and a
non-resumed repeat — and that missing/incomplete GigaAM caches are refused
before any import. It also proves the speech-phrase rules: a supplied public WAV
without `--speech-phrase` is refused, declared phrases are de-duplicated and
matched (present passes, absent fails), built-in synthetic speech keeps the
default checks, a non-Russian language without a public WAV is refused, and the
cache report and summary never expose the absolute GigaAM cache path.

## Evidence checks and reusable seams

The helper imports the sibling `qualify_windows.py` harness the same way
`qualify_office_windows.py` does, so process execution, JSON parsing,
redaction, stage-result shape, blocker classification and the five-stage route
runner stay in one place. Only OCR-specific evidence lives here:

- `_normalize_text` / `_phrase_checks` — normalized exact phrase match and
  recorded order;
- `_write_image_only_pdf` and `_pdf_text_layer_report` — image-only PDF writing
  plus a real local text-extraction proof of an absent text layer;
- `_video_frame_evidence` — static-banner and per-scene checks against each
  frame's timestamp, midpoint and Docling sampler frames;
- `_manifest_evidence` — OCR route, tesseract `rus+eng`, no external endpoint,
  ordered phrases, and resumed-hash checks;
- `_e2e_manifest_evidence` / `_gigaam_cache_report` / `_require_gigaam_cache` —
  production-import picture events, one-frame-per-scene, per-scene OCR text and
  Markdown, and fail-closed GigaAM cache validation (the report exposes only a
  relative layout, never the absolute cache path);
- `_validate_speech_phrases` / `_validate_e2e_language` / `_synthesize_speech`
  (with `_say_voice_for_language`) — require caller-declared public-speech
  phrases, keep the built-in Russian default checks, refuse a non-Russian
  built-in language, and pick a matching TTS voice.

The self-test's known-good bilingual text is a literal, not text recomputed the
way the code draws it, so a check that silently stops matching fails the test.
