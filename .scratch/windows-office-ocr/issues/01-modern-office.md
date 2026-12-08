# 01: Qualify modern Office on native Windows

**Status:** resolved

**Blocked by:** None.

Run DOCX, XLSX and PPTX fixtures on `mxl-win` with the native Docling route. Verify expected content and supported structure, managed assets where present, clean validation and repeat reuse. Report each format separately. No LibreOffice prerequisite.

## Answer

Native `mxl-win`, Windows 11 x64, Python 3.12.16; published `media-import` 0.4.0 installed into a fresh environment and passed dependency checks. Docling 2.121.0. All five stages passed for each of DOCX, XLSX, PPTX with expected content, structure, managed PNG and unchanged resume. The earlier 0.3.0 candidate run also passed but is not used as release evidence. Reproduction helper commit `062d543`; no release needed for the observed behavior.
