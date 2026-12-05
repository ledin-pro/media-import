# 03: Qualify legacy Office on native Windows

**Status:** helper ready; Windows host run pending

**Blocked by:** external `soffice` on `mxl-win` (a separate install decision).

Qualify DOC, XLS and PPT through the legacy route: legacy binary → headless
`soffice` → Open XML → Docling. Verify text, supported structure, validation and
repeat. Use a temporary LibreOffice profile and safe fixtures only. Leave file
associations and system settings unchanged. Independent of modern Office.

## Helper

`scripts/qualify_legacy_office_windows.py` (with self-tests in
`scripts/test_qualify_legacy_office_windows.py`) implements the procedure:

1. Build synthetic `.docx`/`.xlsx`/`.pptx` sources with unique text markers,
   headings, a bullet list, a table and Russian text (no macros, no images in the
   binary fixtures).
2. Convert each source to a genuine binary `.doc`/`.xls`/`.ppt` with the external
   LibreOffice, one throwaway profile per conversion (`-env:UserInstallation=…`)
   and `--headless`. Nothing is installed.
3. Verify each binary with a standard-library Compound File Binary scanner: real
   container, expected module stream (`WordDocument` / `Workbook` /
   `PowerPoint Document`), and no macro or embedded-object storage.
4. Run `inspect`, `import --dry-run`, `import --confirmed`, `validate` and
   `import --confirmed --resume`, checking fixture-specific text, structure,
   order, Russian text, clean validation and unchanged resume in the manifest and
   Markdown. The route must stay `docling`; `MEDIA_IMPORT_OFFICE_FALLBACK=none`
   prevents a silent alternate route.
5. Record the LibreOffice version, whether the default profile was created, and
   a redacted summary with no paths, file names or document text.

## Fixtures for the Windows host

Generated binaries are not committed. Generate them once where LibreOffice is
available and copy the directory to `mxl-win`:

```bash
python scripts/qualify_legacy_office_windows.py --emit-fixtures ./legacy-fixtures
```

`legacy-fixtures/` then contains `legacy-report.doc`, `legacy-sheet.xls`,
`legacy-slides.ppt` and `fixtures.json` (sizes, SHA-256, module, macro-free flag,
LibreOffice version). Confirm the SHA-256 values match `fixtures.json` after the
copy. Alternatively, generate on `mxl-win` itself with the process-local
LibreOffice.

## Local pre-check (not Windows evidence)

Run on the reference Mac against real LibreOffice 26.8.3.1 and the real
`media-import`: all three routes passed all five stages (`status: pass`,
`totals: 3/3`), `macro_free: true`, `cfb: true`, `default_profile_created:
false`, `soffice` external and headless. Fixture assembly is byte-reproducible
across two runs. This proves the helper and checks; it is not Windows evidence.

## Windows acceptance run

On `mxl-win`, with the published wheel and a process-local LibreOffice:

```powershell
python scripts\qualify_legacy_office_windows.py `
  --media-import media-import `
  --fixtures-dir .\legacy-fixtures `
  --run-root .\legacy-run `
  --summary-out .\legacy-summary.json
```

Report each format separately: stages, checks, LibreOffice version, whether the
default profile was created, and any blocker codes. Only then update the support
claim for legacy Office.
