"""Platform capability boundaries for optional upstream components.

Kept free of imports from sibling modules so both `environment` (preflight) and
`ebook_documents` (conversion) can use it without a circular import.

Ebook OCR on Windows
--------------------
`pro-ledin-docling-ebook` 0.2.0 writes its OCR checkpoint with
`atomic_save_document`, which calls `os.open(path.parent, os.O_RDONLY)` after
`os.replace`. Windows cannot open a directory that way, so the call raises
`PermissionError [Errno 13]` *after* the checkpoint file was already replaced.

Only **0.2.0** has been verified to fail this way. Nothing here asserts that
other 0.2.x releases share that implementation. The gate is therefore a
*qualification* boundary, not a bug catalogue:

* 0.2.0 (verified): known broken on Windows.
* Any other release in the supported dependency line: not qualified for ebook
  OCR on Windows, because no release has been verified to work there yet.

`referenced` and `skip` image policies never call the checkpoint writer, so they
are unaffected on every version.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# The only release whose Windows behaviour has actually been exercised.
EBOOK_OCR_WINDOWS_VERIFIED_BROKEN = frozenset({"0.2.0"})
# Supported dependency line from pyproject: pro-ledin-docling-ebook>=0.2,<0.3
EBOOK_SUPPORTED_MINOR_SERIES = "0.2"
EBOOK_DISTRIBUTION = "pro-ledin-docling-ebook"


@dataclass(frozen=True)
class EbookOcrWindowsSupport:
    """Whether ebook OCR may run on this host, and why."""

    blocked: bool
    installed_version: str | None = None
    verified_broken: bool = False
    reason: str | None = None


def is_windows() -> bool:
    return os.name == "nt"


def installed_distribution_version(distribution: str) -> str | None:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover - importlib.metadata is 3.8+
        return None
    try:
        return version(distribution)
    except PackageNotFoundError:
        return None


def release_series(version: str) -> str:
    """Return `major.minor` for a version string, ignoring pre-releases/local tags."""

    base = version.split("+", 1)[0]
    parts = base.split(".")
    if len(parts) >= 2:
        return ".".join(parts[:2])
    return base


def ebook_ocr_windows_support() -> EbookOcrWindowsSupport:
    """Report whether ebook OCR is usable on this host.

    A package that is not installed is left to the existing
    `MISSING_DOCLING_EBOOK` diagnostic rather than reported here.
    """

    if not is_windows():
        return EbookOcrWindowsSupport(blocked=False)
    installed = installed_distribution_version(EBOOK_DISTRIBUTION)
    if installed is None:
        return EbookOcrWindowsSupport(blocked=False)
    base = installed.split("+", 1)[0]
    if base in EBOOK_OCR_WINDOWS_VERIFIED_BROKEN:
        return EbookOcrWindowsSupport(
            blocked=True,
            installed_version=installed,
            verified_broken=True,
            reason=(
                f"pro-ledin-docling-ebook {installed} is verified to fail when it "
                "writes an OCR checkpoint on Windows"
            ),
        )
    if release_series(installed) == EBOOK_SUPPORTED_MINOR_SERIES:
        return EbookOcrWindowsSupport(
            blocked=True,
            installed_version=installed,
            verified_broken=False,
            reason=(
                f"pro-ledin-docling-ebook {installed} is not qualified for ebook "
                "OCR on Windows: no release in the supported "
                f"{EBOOK_SUPPORTED_MINOR_SERIES}.x line has been verified to work "
                "there"
            ),
        )
    return EbookOcrWindowsSupport(blocked=False, installed_version=installed)


def ebook_ocr_unsupported_on_windows() -> bool:
    """True when ebook OCR must not run on this host."""

    return ebook_ocr_windows_support().blocked
