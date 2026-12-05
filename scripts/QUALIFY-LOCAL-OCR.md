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
| `timed-scenes.mp4` | 3 × 6 s scenes with a static English/Russian banner, per-scene change text and an audio track |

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

For the video the helper confirms duration and the presence of both a video and
an audio stream, samples each known scene midpoint with `ffmpeg`, and also runs
Docling's own scene-change sampler. Every sampled frame is OCR'd with the local
`ocr` CLI and must contain the static banner; each frame must also contain the
phrases of the scene its timestamp falls into. A repeat pass must reproduce the
same frame-text signature.

This is a separate frame OCR check, not an end-to-end video import with
`media-import --frame-mode text`. The video stages do not validate imported
Markdown or exercise `media-import --resume`; repeat compares the signatures
of two separately sampled and OCR'd passes. End-to-end video import needs its
own verification.

Audio is the supplied `--public-wav` (so a later real-ASR run is possible) or
locally synthesized speech (Windows `System.Speech`, macOS `say`, or `espeak`).
If no TTS engine exists the helper records `synthetic_tone` and never claims
speech recognition.

## Invocation

```bash
python scripts/qualify_local_ocr_windows.py \
  --run-root ./ocr-run \
  --media-import .venv/bin/media-import \
  --tesseract-bin /path/to/tesseract/bin \
  --ffmpeg-bin /path/to/ffmpeg/bin \
  --public-wav ./public-speech.wav
```

Nothing is installed. Tesseract (`rus`+`eng` traineddata present) and
FFmpeg/FFprobe must be supplied on a process-local PATH via `--tesseract-bin` /
`--ffmpeg-bin`; the helper reports a dependency blocker instead of installing.
Select subsets with `--only image,scanned_pdf,video`; pass `--keep-artifacts` to
inspect fixtures and corpora (they may contain the fixture text). Exit codes
match `qualify_windows.py`: `0` pass, `1` dependency-blocked, `2` failed, `3`
invalid setup.

## Scope of a pass

A pass is evidence for these synthetic bilingual fixtures on the host that ran
it. It is not a general OCR accuracy claim, not a handwriting/photo/CJK claim,
not an ASR-quality claim, and not a support or release claim. Support claims are
updated only in the separate acceptance record, after review.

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
non-resumed repeat.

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
  ordered phrases, and resumed-hash checks.

The self-test's known-good bilingual text is a literal, not text recomputed the
way the code draws it, so a check that silently stops matching fails the test.
