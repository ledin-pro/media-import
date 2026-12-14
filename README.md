# media-import

`media-import` faithfully converts audio, video, documents, images, local folders,
and direct HTTP(S) media URLs into an Obsidian-compatible Markdown corpus.

Docling is the sole media conversion engine. `pro-ledin-ocr` recognizes visual
text in sampled video frames and image-based documents when needed.

`pro-ledin-docling-ebook` converts EPUB, FB2, FB2.ZIP, FBZ, MOBI, AZW, and AZW3
into native Docling documents. Ebook images can be referenced, skipped, or
replaced with resumable OCR text.

Whisper Turbo remains the default transcription route. With
`transcription_provider=auto`, the importer samples several short windows across
the media and routes confidently Russian material to local GigaAM v3; uncertain
or mixed-language material stays on Docling's multilingual Whisper route. Russian
auto-routing falls back to Whisper with a warning when GigaAM is unavailable.

## Install

Install the published package and verify the CLI:

```bash
python -m pip install pro-ledin-media-import
media-import --help
```

On macOS, install the system video dependencies separately:

```bash
brew install ffmpeg
ffmpeg -version
ffprobe -version
```

For native Windows audio/video setup and per-machine ASR selection, see
[Windows audio and video import](references/windows.md). Use a separate Python
virtual environment and put the directory containing `ffmpeg.exe` and
`ffprobe.exe` on the PowerShell process's `PATH`. See the
[`mxl-win` qualification report](scripts/MXL-WIN.md) for the tested environment,
model results, and reproducible commands.

For agent installation from a checkout, copy `SKILL.md` and the complete
`references/` directory into your agent's `media-import` skill directory. The
Python wheel installs the CLI, not the skill or its references.

To install the skill with all of its references in one step, use the CLI:

```bash
media-import install-skill --dest ~/.agents/skills/media-import
```

It copies `SKILL.md` and every file under `references/`, verifies that each
relative link resolves inside the installed directory, and refuses to overwrite
locally edited files unless you add `--force`. The wheel ships the same bundle,
so this installs the version that matches the CLI.

## Install for development

```bash
uv sync --extra dev
uv run media-import --help
```

The development configuration resolves `docling-gigaam` and
`pro-ledin-docling-ebook` from sibling checkouts. Published installations can
install them explicitly:

```bash
python -m pip install 'docling-gigaam>=0.1,<0.2' 'pro-ledin-docling-ebook>=0.2,<0.3'
```

The published `docling` package supplies standard document support, while
`docling-slim[format-audio]` supplies the ASR dependencies. Video frame
sampling uses the standard Docling dependencies; speaker diarization is disabled.
The platform-appropriate Whisper backend is declared directly because it is also
used by the automatic language detector: MLX Whisper on Apple Silicon and native
Whisper on supported non-Apple Python versions. Docling media conversion and
language sampling require `ffmpeg` and `ffprobe`. Model downloads are never
started by `inspect` or `--dry-run`.

## Workflow

```bash
uv run media-import inspect ./recordings --output-dir ~/vault/sources/demo
uv run media-import import ./recordings --output-dir ~/vault/sources/demo --dry-run
uv run media-import import ./recordings --output-dir ~/vault/sources/demo --confirmed

# Add sampled frame text without transcribing speech or reimporting documents.
uv run media-import import ./recordings --output-dir ~/vault/sources/demo \
  --only media,indexes --media-stages frames --frame-mode text --dry-run
```

`--output-dir` accepts any directory; Obsidian is not required. Use the same
source on subsequent imports. To move it, preview `media-import rebind
--source NEW_SOURCE --output-dir DESTINATION`; to remove missing entries,
preview `media-import prune --output-dir DESTINATION`. Neither preview changes
files. Use `--help` for the confirmation flags.

```sh
uv run media-import validate --output-dir ~/vault/sources/demo --source ./recordings --strict
uv run media-import status --output-dir ~/vault/sources/demo
```

The first real import requires the exact dry-run plan to have been confirmed by
the caller with `--confirmed`. An OpenCode agent should show the dry-run to the
user before adding this flag.

## Configuration

CLI arguments override environment variables, which override `config.json`.
See `config.example.json` and `references/routing.md`.

The canonical environment prefix is `MEDIA_IMPORT_`. Credentials are never
written to the manifest or included in cache-profile hashes.

Document and frame OCR use separate settings: `MEDIA_IMPORT_OCR_DOCUMENT_ENGINE`
and `MEDIA_IMPORT_OCR_FRAME_ENGINE`, with optional comma-separated
`MEDIA_IMPORT_OCR_DOCUMENT_CHAIN` and `MEDIA_IMPORT_OCR_FRAME_CHAIN`. The old
`MEDIA_IMPORT_OCR_ENGINE` is a frame-only alias. PDFs use the pagewise `ocr`
route: locally extract usable text and tables, and OCR only pages needing it.
Selecting vision for frames never selects it for documents. The parent shell's
`OCR_AUTO_ESCALATE` does not implicitly configure either chain.
PDF imports require `pro-ledin-ocr` 0.7.1 or later in the 0.7 series: the
`ocr --probe` CLI must expose `page_routes` and `routing`. Development with the
editable `../ocr` dependency requires that sibling checkout to contain the
pagewise changes as well.

`--huggingface-cache-dir` and `MEDIA_IMPORT_HUGGINGFACE_CACHE_DIR` optionally
set the Hugging Face home used by MLX Whisper, Docling Whisper, and GigaAM. When
unset, media-import leaves Hugging Face's `HF_HOME`/`HF_HUB_CACHE` settings and
system default unchanged. Native Whisper continues to use `<cache-dir>/whisper`.

To transcribe Russian media with GigaAM v3:

```bash
MEDIA_IMPORT_TRANSCRIPTION_PROVIDER=gigaam \
MEDIA_IMPORT_LANGUAGE=ru \
media-import inspect ./recordings --output-dir ~/vault/sources/demo
```

When no transcription model is explicitly configured, provider `gigaam` uses
`v3_e2e_rnnt`; every other provider keeps the `whisper_turbo` default. GigaAM v3
accepts `auto`, `ru`, `rus`, or `russian` and rejects other explicit languages.
The checksum-verified official model downloads into the configured Hugging Face
cache on first real conversion. Long recordings use local Silero long-form processing.
No API token is required.

The package fallback for ebooks is referenced images. For per-book choices,
write a JSON object keyed by the inventory `source_path`:

`ebook-image-policies.json`:

```json
{
  "fiction/book.epub": "referenced",
  "reference/book.epub": "skip",
  "manual/book.epub": "ocr"
}
```

```bash
media-import import ./books --output-dir ~/vault/sources/books \
  --ebook-image-policies-file ebook-image-policies.json --dry-run --json
```

Use `--ebook-image-policy skip` to omit images. Use `ocr` to replace each image
occurrence with recognized text; OCR requires `--ebook-ocr-prompt` (or prompt
file), vision endpoint credentials, and explicit external-processing approval.
The same `--ebook-image-policies-file` must be passed to the confirmed import.
MOBI/AZW/AZW3 additionally require `mobitool` or Calibre `ebook-convert`.

Same-directory ebook files with the same basename are treated as format variants.
The default canonical format order is `epub,fb2,mobi,azw3,azw,fbz,fb2.zip`; use
`--ebook-format-preference` or `MEDIA_IMPORT_EBOOK_FORMAT_PREFERENCE` to change it.
Variant content is not compared, and only the selected canonical source is converted.
