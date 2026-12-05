# 02: Qualify local OCR on native Windows

**Status:** claimed

**Blocked by:** None; isolated Tesseract runtime and bilingual fixture helper are in progress.

Verify native Tesseract (`rus`, `eng`) recognizes known phrases in images, scanned PDFs and video frames. Require meaningful validation and unchanged repeat; text-layer extraction alone does not count. Stage only checked official files, with no system install or global PATH change. Record versions and exact blockers.

## Evidence to date

On native Windows 11 x64, published `media-import` 0.4.0 with isolated Tesseract 5.5.5 (`eng`, `osd`, `rus`) passed all five stages for the bilingual image. An image-only PDF (text layer confirmed absent) passed all five stages after PyMuPDF 2.2 was added to the test environment. The first video import and validation passed, including expected OCR text in all three scenes; the test harness needs to check an expected speech phrase from the supplied public WAV before accepting the repeat stage.
