# Native Windows Office and OCR qualification

Scope: `mxl-win`, native PowerShell and Windows Python. Use synthetic/public fixtures and isolated tools, caches, and output. Record versions, evidence, and exact blockers. Update support claims only for routes that pass. No release without separate approval.

## Independent acceptance work

1. Modern Office: DOCX, XLSX, PPTX via Docling. Verify fixture-specific text, supported structure and order, managed images where applicable, validation and unchanged repeat. No LibreOffice prerequisite.
2. Local OCR: Tesseract with `rus` and `eng`. Verify expected Russian and English phrases in a text-bearing image, a scanned PDF with no text layer, and a sampled video frame. Verify order, validation, and repeat. No external OCR service.
3. Legacy Office: DOC, XLS, PPT via headless `soffice`, temporary profile and safe fixtures only. Verify text, supported structure, validation and repeat. Independent of modern Office. Leave file associations and system settings unchanged.
4. Ebook image OCR: separate upstream PR in `docling-ebook`, test via an isolated wheel. Interrupt after the first image checkpoint is durable and verify resume recognizes only remaining images. Preserve `skip` and `referenced`; do not lift the public Windows gate until a tested dependency version can be selected.

Use process-local PATH for Tesseract and LibreOffice. Seek separate approval if a system install is required. Vulkan is tracked separately.
