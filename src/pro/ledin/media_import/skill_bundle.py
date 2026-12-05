"""Install the agent skill, with every linked reference, as one bundle.

The Python wheel ships the ``media-import`` CLI. The agent-facing skill is a
separate deliverable: ``SKILL.md`` plus the ``references/`` files it links. A
copy that omits a reference still imports media but breaks the first time the
agent follows a pointer to it, so this module installs the whole bundle and
refuses to install a bundle whose relative links do not resolve.

The packaged copy in the wheel is authoritative. The source checkout is only a
fallback so a development install works before a wheel is built.
"""

from __future__ import annotations

import posixpath
import re
import stat as stat_module
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from .paths import PathSafetyError, atomic_write

PACKAGE = "pro.ledin.media_import"
SKILL_FILENAME = "SKILL.md"
REFERENCES_DIR = "references"

# `[text](target)` and `[text](target "title")`; an absolute URL or a pure
# fragment is not a file inside the bundle.
_LINK = re.compile(r"\[[^\]]*\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|#|/)")


class SkillBundleError(RuntimeError):
    """Raised when the skill bundle is missing, incomplete, or unsafe to write."""


@dataclass(frozen=True)
class InstallResult:
    destination: Path
    files: tuple[str, ...]
    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)

    def public_dict(self) -> dict[str, Any]:
        return {
            "destination": str(self.destination),
            "files": list(self.files),
            "written": list(self.written),
            "unchanged": list(self.unchanged),
        }


def relative_links(text: str) -> list[str]:
    """Return in-bundle link targets from Markdown, dropping URLs and anchors."""

    targets: list[str] = []
    for match in _LINK.finditer(text):
        target = match.group(1)
        if _EXTERNAL.match(target):
            continue
        targets.append(target.split("#", 1)[0])
    return targets


def _is_link(path: Path) -> bool:
    """True for a POSIX symlink or a Windows reparse point."""

    try:
        info = path.lstat()
    except OSError:
        return False
    if stat_module.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attributes & reparse)


def _link_error(path: Path, role: str) -> SkillBundleError:
    return SkillBundleError(
        f"The skill {role} {path} is a symbolic link or reparse point; refusing "
        "to follow it."
    )


def _reject_links_below(root: Path, name: str, role: str) -> None:
    """Reject a link on any path component from `root` down to `name`."""

    current = root
    for part in Path(name).parts:
        current = current / part
        if _is_link(current):
            raise _link_error(current, role)
        if not current.exists():
            return


def _packaged_root() -> Path | None:
    """The copy installed inside the wheel, if this is a packaged install."""

    try:
        anchor = resources.files(PACKAGE)
    except (ModuleNotFoundError, TypeError):
        return None
    candidate = Path(str(anchor)) / "skill"
    return candidate if (candidate / SKILL_FILENAME).is_file() else None


def _checkout_root() -> Path | None:
    """The repository root, for an editable install that has no packaged copy."""

    candidate = Path(__file__).resolve().parents[4]
    return candidate if (candidate / SKILL_FILENAME).is_file() else None


def bundle_root() -> Path:
    for finder in (_packaged_root, _checkout_root):
        root = finder()
        if root is not None:
            return root
    raise SkillBundleError(
        "The media-import skill bundle is not installed. Reinstall "
        "'pro-ledin-media-import' to restore SKILL.md and references/."
    )


def _relative_files(root: Path) -> list[str]:
    references = root / REFERENCES_DIR
    if not references.is_dir():
        return [SKILL_FILENAME]
    return [
        SKILL_FILENAME,
        *(
            f"{REFERENCES_DIR}/{path.name}"
            for path in sorted(references.glob("*.md"))
        ),
    ]


def bundle_files() -> list[str]:
    """Relative paths of every file ``install_skill`` distributes."""

    return _relative_files(bundle_root())


def _distributed_target(name: str, target: str) -> str | None:
    """Resolve a link relative to the bundle root, or None when it escapes."""

    joined = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
    if joined in {".", ".."} or joined.startswith("../"):
        return None
    return joined


def verify_bundle(root: Path) -> None:
    """Fail if the bundle is missing a file or has an unresolved relative link.

    A relative link may only point at a file this module actually installs. A
    file that happens to sit next to the bundle is not distributed, so a link to
    it would still break in the installed copy. Anchor-only links, external URLs,
    and ``mailto:`` links carry no bundle file and are left alone.
    """

    if _is_link(root):
        raise _link_error(root, "bundle root")
    if not (root / SKILL_FILENAME).is_file():
        raise SkillBundleError(f"The skill bundle has no {SKILL_FILENAME} at {root}")
    if not (root / REFERENCES_DIR).is_dir():
        raise SkillBundleError(f"The skill bundle has no {REFERENCES_DIR}/ at {root}")
    if _is_link(root / REFERENCES_DIR):
        raise _link_error(root / REFERENCES_DIR, f"{REFERENCES_DIR}/ directory")
    names = _relative_files(root)
    distributed = set(names)
    for name in names:
        _reject_links_below(root, name, "bundle path")
        path = root / name
        if path.is_dir() or not path.is_file():
            raise SkillBundleError(f"The skill bundle path {name} is not a regular file")
        for target in relative_links(path.read_text(encoding="utf-8")):
            resolved = _distributed_target(name, target)
            if resolved is None or resolved not in distributed:
                raise SkillBundleError(
                    f"The skill bundle links {name} -> {target}, which is not a "
                    "distributed bundle file"
                )


def _check_destination(destination: Path, names: list[str]) -> None:
    """Refuse a destination or file that would redirect a write elsewhere."""

    if _is_link(destination):
        raise _link_error(destination, "destination")
    if destination.exists() and not destination.is_dir():
        raise SkillBundleError(f"The skill destination {destination} is not a directory")
    root = destination.resolve()
    for name in names:
        target = destination / name
        parent = destination
        for part in Path(name).parts[:-1]:
            parent = parent / part
            if _is_link(parent):
                raise _link_error(parent, "destination directory")
            if parent.exists() and not parent.is_dir():
                raise SkillBundleError(
                    f"The skill destination path {parent} is not a directory"
                )
        if _is_link(target):
            raise _link_error(target, "destination file")
        if target.exists():
            if not target.is_file():
                raise SkillBundleError(
                    f"The skill destination {target} is not a regular file; "
                    "refusing to replace it"
                )
            if not target.resolve().is_relative_to(root):
                raise SkillBundleError(
                    f"The skill destination {target} resolves outside {root}; "
                    "refusing to write it."
                )


def install_skill(destination: Path, *, force: bool = False) -> InstallResult:
    """Copy the bundle into `destination`, refusing to clobber local edits.

    Reinstalling is idempotent: identical files are left untouched. A file that
    differs from the bundle is a local edit, so installation stops rather than
    overwrite it unless `force` is set. Changed files are replaced atomically,
    through the same helper the rest of the package uses for corpus writes, so a
    failure cannot leave a half-written skill behind.

    Symbolic links and reparse points are rejected on both sides: the bundle
    must be a plain directory of regular files, and the destination must not
    redirect a write outside itself.
    """

    root = bundle_root()
    verify_bundle(root)
    names = _relative_files(root)
    _check_destination(destination, names)
    resolved_destination = destination.resolve()

    conflicts: list[str] = []
    for name in names:
        target = destination / name
        if target.is_file() and target.read_bytes() != (root / name).read_bytes():
            conflicts.append(name)
    if conflicts and not force:
        raise SkillBundleError(
            "Refusing to overwrite locally modified skill files: "
            + ", ".join(conflicts)
            + ". Re-run with --force to replace them."
        )

    written: list[str] = []
    unchanged: list[str] = []
    destination.mkdir(parents=True, exist_ok=True)
    for name in names:
        source = root / name
        target = destination / name
        _reject_links_below(destination, name, "destination path")
        payload = source.read_bytes()
        try:
            replaced = atomic_write(target, payload, [resolved_destination])
        except PathSafetyError as exc:
            raise SkillBundleError(str(exc)) from exc
        (written if replaced else unchanged).append(name)

    return InstallResult(
        destination=resolved_destination,
        files=tuple(names),
        written=written,
        unchanged=unchanged,
    )
