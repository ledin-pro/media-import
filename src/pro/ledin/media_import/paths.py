from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unicodedata
from collections.abc import Iterable
from pathlib import Path

# Windows reserves these device names in every directory, with or without an
# extension.  Writing `CON.md` (or `aux/notes.md`) fails or targets a device, so
# sanitized path components must never be one of them.
WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)
WINDOWS_INVALID_CHARACTERS = frozenset('<>:"/\\|?*')
MAX_COMPONENT_LENGTH = 120


class PathSafetyError(ValueError):
    """Raised when an operation would escape an approved root."""


def _replace_with_retry(source: str, destination: Path) -> None:
    """Replace a file, retrying transient Windows sharing violations.

    On Windows `os.replace` can raise `PermissionError` while another process
    (an indexer, antivirus scanner, or editor) briefly holds the destination
    open.  A short bounded retry keeps atomic writes working there without
    hiding a permanent failure.
    """

    for attempt in range(3):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def ensure_write_path(path: Path, roots: Iterable[Path]) -> Path:
    resolved = path.resolve()
    if not any(is_within(resolved, root) for root in roots):
        raise PathSafetyError(f"Refusing to write outside approved roots: {resolved}")
    return resolved


def atomic_write(path: Path, content: str | bytes, roots: Iterable[Path]) -> bool:
    destination = ensure_write_path(path, roots)
    payload = content.encode("utf-8") if isinstance(content, str) else content
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.read_bytes() == payload:
        return False
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
    return True


def safe_stem(value: str) -> str:
    """Return a filename component that is safe on macOS, Linux, and Windows.

    Apart from control characters and path separators, Windows also rejects
    ``<>:"|?*`` and trailing dots or spaces, and reserves device names such as
    ``CON`` or ``LPT1``.  Non-ASCII text (for example Cyrillic lecture titles)
    is preserved verbatim.
    """

    normalized = unicodedata.normalize("NFC", value).strip()
    translated = "".join(
        "-"
        if char in WINDOWS_INVALID_CHARACTERS or unicodedata.category(char).startswith("C")
        else char
        for char in normalized
    )
    collapsed = "-".join(translated.split()).strip(" .-")
    if not collapsed:
        return "source"
    # Keep well under the 255-byte component limit when multibyte characters are
    # involved; Windows measures paths in UTF-16 code units.
    if len(collapsed) > MAX_COMPONENT_LENGTH:
        digest = hashlib.sha256(collapsed.encode("utf-8")).hexdigest()[:8]
        collapsed = f"{collapsed[:MAX_COMPONENT_LENGTH].rstrip(' .-')}-{digest}"
    if collapsed.split(".")[0].casefold() in WINDOWS_RESERVED_NAMES:
        collapsed = f"{collapsed}-item"
    return collapsed.rstrip(" .-") or "source"


def output_path_for(relative_path: str, output_root: Path, source_hash: str) -> Path:
    source = Path(relative_path)
    parts = [safe_stem(part) for part in source.parts[:-1]]
    stem = safe_stem(source.stem)
    candidate = output_root.joinpath(*parts, f"{stem}.md")
    if candidate.exists():
        content = candidate.read_text(encoding="utf-8", errors="replace")
        if "importer: media-import" not in content and 'importer: "media-import"' not in content:
            candidate = candidate.with_name(f"{stem}-{source_hash[:8]}.md")
    return ensure_write_path(candidate, [output_root])
