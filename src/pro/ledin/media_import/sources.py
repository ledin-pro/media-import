from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse, urlunparse

# `C:\media\lecture.mp4` and `C:/media/lecture.mp4`. urlparse() treats the
# leading `c:` as a scheme, so Windows drive paths must be recognized before any
# scheme handling.
_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
# `\\server\share\folder`, and the extended-length `\\?\C:\...` form.
_WINDOWS_UNC_PATH = re.compile(r"^\\\\[^\\/]+[\\/][^\\/]+")


class SourceError(ValueError):
    """Raised when a source cannot be resolved safely."""


def is_windows() -> bool:
    """Single seam for Windows detection; tests patch this, not `os.name`.

    Patching `os.name` globally also changes how `pathlib` builds paths: on
    Python 3.11 the flavour's support flag is fixed at import time, so a later
    `os.name = "nt"` makes `Path(...)` try to build a `WindowsPath` and raise
    `NotImplementedError`. Callers therefore go through this helper.
    """

    return os.name == "nt"


@dataclass(frozen=True)
class ResolvedSource:
    original: str
    kind: str
    local_path: Path | None
    source_uri: str | None
    display_name: str


def sanitize_uri(uri: str) -> str:
    parsed = urlparse(uri)
    hostname = parsed.hostname or ""
    netloc = hostname
    if parsed.port:
        netloc = f"{hostname}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, ""))


def is_windows_drive_path(value: str) -> bool:
    return bool(_WINDOWS_DRIVE_PATH.match(value))


def is_windows_unc_path(value: str) -> bool:
    return bool(_WINDOWS_UNC_PATH.match(value))


def file_uri_to_path(parsed: object, value: str) -> Path:
    """Convert a `file:` URI to a local path on POSIX and Windows.

    `urlparse("file:///C:/x")` yields path `/C:/x`, which is not the Windows
    path the user meant. A `file://server/share` URI carries the share in
    `netloc`; on Windows it must be reassembled as a UNC path
    (`\\\\server\\share`), while on POSIX such a URI cannot address a local file.
    """

    scheme_path = getattr(parsed, "path", "") or ""
    netloc = getattr(parsed, "netloc", "") or ""
    if netloc and netloc.casefold() != "localhost":
        if not is_windows():
            raise SourceError(
                "file:// URIs with a remote host are only supported on Windows; "
                f"mount the share or pass a local path: {value}"
            )
        return Path(f"//{netloc}{unquote(scheme_path)}")
    decoded = unquote(scheme_path)
    # Windows file URIs keep the drive letter as `/C:/...`; drop the leading
    # slash so `Path` sees `C:/...` instead of a path relative to the drive root.
    if re.match(r"^/[A-Za-z]:([\\/]|$)", decoded):
        return Path(decoded[1:]).expanduser()
    return Path(decoded).expanduser()


def resolve_source(value: str) -> ResolvedSource:
    if is_windows_drive_path(value) or is_windows_unc_path(value):
        path = Path(value).expanduser().resolve()
        if not path.exists():
            raise SourceError(f"Source does not exist: {path}")
        return ResolvedSource(
            value, "directory" if path.is_dir() else "file", path, None, path.name
        )
    parsed = urlparse(value)
    if parsed.scheme == "file":
        path = file_uri_to_path(parsed, value).resolve()
        if not path.exists():
            raise SourceError(f"Source does not exist: {path}")
        return ResolvedSource(
            value, "directory" if path.is_dir() else "file", path, None, path.name
        )
    if parsed.scheme in {"http", "https"}:
        if parsed.username or parsed.password:
            raise SourceError("Credential-bearing source URLs are not supported")
        name = Path(unquote(parsed.path)).name or parsed.hostname or "remote-source"
        return ResolvedSource(value, "remote", None, sanitize_uri(value), name)
    if parsed.scheme:
        raise SourceError(f"Unsupported source scheme: {parsed.scheme}")
    path = Path(value).expanduser().resolve()
    if not path.exists():
        raise SourceError(f"Source does not exist: {path}")
    return ResolvedSource(value, "directory" if path.is_dir() else "file", path, None, path.name)
