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

import re
import shutil
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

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
    files = [SKILL_FILENAME]
    files.extend(
        f"{REFERENCES_DIR}/{path.name}"
        for path in sorted((root / REFERENCES_DIR).glob("*.md"))
    )
    return files


def bundle_files() -> list[str]:
    return _relative_files(bundle_root())


def verify_bundle(root: Path) -> None:
    """Fail if the bundle is missing a file or has an unresolved relative link."""

    if not (root / SKILL_FILENAME).is_file():
        raise SkillBundleError(f"The skill bundle has no {SKILL_FILENAME} at {root}")
    if not (root / REFERENCES_DIR).is_dir():
        raise SkillBundleError(f"The skill bundle has no {REFERENCES_DIR}/ at {root}")
    for name in _relative_files(root):
        path = root / name
        if not path.is_file():
            raise SkillBundleError(f"The skill bundle is missing {name}")
        for target in relative_links(path.read_text(encoding="utf-8")):
            if not (path.parent / target).is_file():
                raise SkillBundleError(
                    f"The skill bundle links {name} -> {target}, which does not exist"
                )


def install_skill(destination: Path, *, force: bool = False) -> InstallResult:
    """Copy the bundle into `destination`, refusing to clobber local edits.

    Reinstalling is idempotent: identical files are left untouched. A file that
    differs from the bundle is a local edit, so installation stops rather than
    overwrite it unless `force` is set.
    """

    root = bundle_root()
    verify_bundle(root)
    names = _relative_files(root)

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
        if target.is_file() and target.read_bytes() == source.read_bytes():
            unchanged.append(name)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        written.append(name)

    return InstallResult(
        destination=destination.resolve(),
        files=tuple(names),
        written=written,
        unchanged=unchanged,
    )
