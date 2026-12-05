# 02: Qualify local OCR on native Windows

**Status:** resolved

**Blocked by:** None.

Verify native Tesseract (`rus`, `eng`) recognizes known phrases in images, scanned PDFs and video frames. Require meaningful validation and unchanged repeat; text-layer extraction alone does not count. Stage only checked official files, with no system install or global PATH change. Record versions and exact blockers.

## Evidence to date

On native Windows 11 x64, published `media-import` 0.4.0 with isolated Tesseract 5.5.5 (`eng`, `osd`, `rus`) passed all five stages for the bilingual image. An image-only PDF (text layer confirmed absent) passed all five stages after PyMuPDF 2.2 was added to the test environment. The first video import and validation passed, including expected OCR text in all three scenes; the earlier harness searched for synthetic speech not present in the supplied public WAV.

## Answer

The corrected harness used a phrase declared from the public FLEURS reference before running. The final native run passed all five stages for all three routes: image, scanned PDF, and `video_e2e` through production `--frame-mode text`. The video checked three known bilingual scenes, text in the matching Markdown blocks, a separate GigaAM CPU speech transcript, clean validation and unchanged resumed output. No external OCR engine ran. This confirms those fixtures and prerequisites, not general recognition accuracy.
