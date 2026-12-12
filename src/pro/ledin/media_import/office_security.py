from __future__ import annotations

import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

MAX_OFFICE_MEMBERS = 10_000
MAX_OFFICE_BYTES = 4 * 1024 * 1024 * 1024
MAX_OFFICE_EXPANSION_RATIO = 200
LEGACY_OFFICE_EXTENSIONS = {".doc", ".xls", ".ppt"}
REFERENCED_OFFICE_EXTENSIONS = {".docx", ".xlsx", ".pptx"}

# Relationship types that resolve to an image. Only these may carry an external
# target and be downgraded to a reported, not-fetched image; every other
# external relationship (templates, OLE, hyperlinks, data sources) stays a hard
# rejection.
IMAGE_RELATIONSHIP_SUFFIX = "/image"
# An external target is anything with a URI scheme (`http:`, `file:`, ...), an
# absolute filesystem path, or a UNC/backslash root. It is never fetched.
_ABSOLUTE_TARGET = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|/|\\\\)")
_RELATIONSHIP_ELEMENT = re.compile(r"<(?:Relationship)\b[^>]*?/?>(?:</Relationship>)?", re.DOTALL)
_TARGET_ATTR = re.compile(r'\bTarget="([^"]*)"')
_TARGET_MODE_ATTR = re.compile(r'\bTargetMode="([^"]*)"')
_RELATIONSHIP_TYPE_ATTR = re.compile(r'\bType="([^"]*)"')


class OfficeSecurityError(ValueError):
    """Raised when an Office container contains unsafe active content."""


class OfficeDependencyError(RuntimeError):
    """Raised when a required Office conversion dependency is unavailable."""

    code = "missing_soffice"


@dataclass(frozen=True)
class OfficeInspection:
    members: int
    uncompressed_bytes: int
    # External image targets found in relationship parts. They are reported and
    # stripped from the staged copy; nothing external is ever fetched.
    external_images: tuple[str, ...] = field(default_factory=tuple)


def find_soffice() -> str | None:
    """Return the installed LibreOffice command, if available."""
    return shutil.which("soffice") or shutil.which("libreoffice")


def require_soffice() -> str:
    executable = find_soffice()
    if executable is None:
        raise OfficeDependencyError(
            "Legacy Office import requires LibreOffice (soffice); install LibreOffice and retry"
        )
    return executable


def _external_image_targets(payload: bytes) -> tuple[list[str], list[str]]:
    """Split relationship targets into external images and everything else.

    Returns ``(external_images, unsafe_targets)``. A relationship whose target is
    external is an external image only when its ``Type`` ends in ``/image``;
    every other external relationship is unsafe and reported separately.
    """

    text = payload.decode("utf-8", errors="replace")
    external_images: list[str] = []
    unsafe: list[str] = []
    for match in _RELATIONSHIP_ELEMENT.finditer(text):
        element = match.group(0)
        target = _TARGET_ATTR.search(element)
        if target is None:
            continue
        mode = _TARGET_MODE_ATTR.search(element)
        is_external = (mode is not None and mode.group(1).casefold() == "external") or bool(
            _ABSOLUTE_TARGET.match(target.group(1))
        )
        if not is_external:
            continue
        relation_type = _RELATIONSHIP_TYPE_ATTR.search(element)
        is_image = relation_type is not None and relation_type.group(1).endswith(
            IMAGE_RELATIONSHIP_SUFFIX
        )
        if is_image:
            external_images.append(target.group(1))
        else:
            unsafe.append(target.group(1))
    return external_images, unsafe


def inspect_office_package(path: Path) -> OfficeInspection:
    """Validate an Office package before any converter sees it.

    Macros, OLE, ActiveX, unsafe member paths, oversized archives, and any
    external relationship that is not an image are rejected outright. External
    *image* relationships are the one narrow exception: they cannot execute and
    are never fetched. They are reported in ``external_images`` so the caller can
    convert a sanitized copy and warn that those images were skipped.
    """

    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_OFFICE_MEMBERS:
                raise OfficeSecurityError("Office container has too many members")
            unpacked = sum(member.file_size for member in members)
            packed = sum(member.compress_size for member in members)
            if unpacked > MAX_OFFICE_BYTES:
                raise OfficeSecurityError("Office container exceeds the size limit")
            if packed > 0 and unpacked / packed > MAX_OFFICE_EXPANSION_RATIO:
                raise OfficeSecurityError("Office container exceeds the expansion-ratio limit")
            external_images: list[str] = []
            for member in members:
                normalized = PurePosixPath(member.filename.replace("\\", "/"))
                if normalized.is_absolute() or ".." in normalized.parts:
                    raise OfficeSecurityError(f"Unsafe Office member path: {member.filename}")
                name = member.filename.casefold()
                if any(
                    marker in name
                    for marker in (
                        "vbaproject.bin",
                        "/activex/",
                        "/embeddings/",
                        "oleobject",
                    )
                ):
                    raise OfficeSecurityError(
                        f"Office active or embedded content is not allowed: {member.filename}"
                    )
                if name.endswith(".rels"):
                    images, unsafe = _external_image_targets(archive.read(member))
                    external_images.extend(images)
                    if unsafe:
                        raise OfficeSecurityError(
                            f"External Office relationship is not allowed: {member.filename}"
                        )
    except zipfile.BadZipFile as exc:
        raise OfficeSecurityError(f"Invalid Office container: {path}") from exc
    return OfficeInspection(len(members), unpacked, tuple(dict.fromkeys(external_images)))


def stage_sanitized_office(source: Path, destination: Path) -> list[str]:
    """Write a copy of an Office package with external image targets removed.

    Only external image relationships are stripped; embedded images and every
    internal relationship stay intact. The caller hands this copy — never the
    original — to a converter, so an external target cannot be fetched. The
    returned list contains the removed targets for reporting.
    """

    removed: list[str] = []
    try:
        with (
            zipfile.ZipFile(source) as archive,
            zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as staged,
        ):
            for member in archive.infolist():
                payload = archive.read(member)
                if member.filename.endswith(".rels"):
                    rewritten, dropped = _strip_external_image_relationships(payload)
                    if dropped:
                        removed.extend(dropped)
                        payload = rewritten
                staged.writestr(member, payload)
    except (zipfile.BadZipFile, OSError) as exc:
        raise OfficeSecurityError(
            f"Could not stage a sanitized Office copy for {source.name}: {exc}"
        ) from exc
    return removed


def _strip_external_image_relationships(payload: bytes) -> tuple[bytes, list[str]]:
    """Remove external image relationship elements, keeping everything else."""

    text = payload.decode("utf-8", errors="replace")
    dropped: list[str] = []

    def replace(match: re.Match[str]) -> str:
        element = match.group(0)
        target = _TARGET_ATTR.search(element)
        relation_type = _RELATIONSHIP_TYPE_ATTR.search(element)
        if target is None or relation_type is None:
            return element
        if not relation_type.group(1).endswith(IMAGE_RELATIONSHIP_SUFFIX):
            return element
        mode = _TARGET_MODE_ATTR.search(element)
        is_external = (mode is not None and mode.group(1).casefold() == "external") or bool(
            _ABSOLUTE_TARGET.match(target.group(1))
        )
        if not is_external:
            return element
        dropped.append(target.group(1))
        return ""

    rewritten = _RELATIONSHIP_ELEMENT.sub(replace, text)
    return rewritten.encode("utf-8"), dropped
