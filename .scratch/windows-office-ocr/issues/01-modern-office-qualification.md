# 01 Modern Office qualification helper and fixtures

Status: resolved

Blocked by: none

## Answer

Added `scripts/qualify_office_windows.py` (standard-library evidence checks plus
Office fixture generation) and `scripts/test_qualify_office_windows.py`
(synthetic fake-executable suite, 96 checks). Scoped to
`../windows-office-ocr/spec.md` item 1: DOCX, XLSX and PPTX through Docling only,
no LibreOffice prerequisite, with managed images where the format supports them.

What the helper does, per route (`docx`, `xlsx`, `pptx`):

1. Generates a small, reproducible OOXML fixture (unique text markers, headings,
   a bullet list, a table, a deterministic PNG marker image, and Cyrillic text)
   into `<run-root>/office тест/`. Pre-generated fixtures can be supplied with
   `--fixtures-dir` instead.
2. Runs `inspect`, `import --dry-run`, `import --confirmed`, `validate` and
   `import --confirmed --resume` through the real `media-import` executable with
   a scrubbed environment. `MEDIA_IMPORT_OFFICE_FALLBACK=none` is forced and
   `soffice`/`libreoffice` are removed from the child `PATH`, so a pass proves no
   LibreOffice prerequisite.
3. Checks evidence in the manifest and Markdown, not exit codes alone:
   fixture phrases present and in order; heading structure, bullet list and
   Markdown table rows; managed image referenced under `<stem>_artifacts/` with
   matching SHA-256, size and `image/png`, and pixels matching the marker;
   `conversion_route == "docling"`; clean validation; and a resume run recorded
   as `resumed` with unchanged Markdown and image-asset hashes.
4. Writes a redacted `summary.json` (routes, stage outcomes, checks, versions,
   blockers) and removes generated corpora/caches unless `--keep-artifacts`.

Reuse: process execution, JSON parsing, redaction, the route/stage result shape
and dependency blocker summarising come from the sibling `qualify_windows.py`;
the helper only overrides the fifth stage name and adds Office-specific blocker
codes.

## Exact commands

Self-test (synthetic, no host tools):

```bash
python scripts/test_qualify_office_windows.py
```

Local sanity run against a real `media-import` (macOS, passes: 3/3):

```bash
.venv/bin/python ../media-import-modern-office/scripts/qualify_office_windows.py \
  --media-import .venv/bin/media-import \
  --run-root /tmp/realoffice5
```

Reference host run on `mxl-win` (main session runs this):

```powershell
python scripts\qualify_office_windows.py `
  --media-import C:\path\to\venv\Scripts\media-import.exe `
  --run-root C:\qual\office-2026-12-05
```

Add `--keep-artifacts` to inspect corpora, `--only docx,xlsx` to narrow routes,
or `--fixtures-dir` to reuse pre-generated fixtures.

## Evidence on this host

- `python scripts/test_qualify_office_windows.py` -> `96 passed, 0 failed`.
- `python scripts/test_qualify_windows.py` -> `41 passed, 0 failed` (unchanged).
- `python scripts/test_benchmark_asr.py` -> `43 passed, 0 failed` (unchanged).
- Real Docling 2.121.0 run, macOS arm64, `soffice` present but hidden:
  `status: pass`, `totals: {routes: 3, pass: 3}`. All five stages pass per route
  with `office_image_asset_hash`, `office_structure_*`, `resume_resumed` and
  `resume_output_unchanged` true.
- `ruff check scripts` and `mypy scripts/qualify_office_windows.py` clean.

Windows acceptance is not claimed here: this host is macOS. The main session
runs the helper on `mxl-win`; only that run can support the Windows claim.

## Comments

- Fixture bytes are normalized (fixed ZIP member timestamps and
  `docProps/core.xml` created/modified) so two generations are byte-identical and
  source/output hashes change only with fixture content.
- The XLSX fixture has no headings or bullets, so its spec omits those checks;
  PDF/list structure is covered by the DOCX and PPTX routes.
- No release, PR, publication or host access is part of this ticket.
