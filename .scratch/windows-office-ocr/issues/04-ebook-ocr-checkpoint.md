# 04: Qualify ebook OCR checkpoint resume on Windows

**Status:** in-review

**Blocked by:** None for upstream checkpoint testing; the public media-import gate stays until tested released dependency selection.

Upstream fix worktree passed its test suite and a local wheel was installed in a fresh native Python 3.12.16 environment on `mxl-win`. The interrupted run called the callback for `page-1.png`; resume called it for `page-2.png` and `page-3.png` only. Result: completed, 3 unique images. The fixture uses a deterministic callback to check persistence, not OCR recognition accuracy. No public media-import gate or dependency constraint was changed. Next: upstream review and separate release decision.
