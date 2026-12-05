"""A built wheel installs a working skill outside the source checkout.

This is the release-shaped check: build the wheel the same way the release
workflow does, install it with no project context, and run the installed CLI
from a neutral directory. The skill bundle must come from the wheel, not from
the checkout, and every reference must resolve from the installed copy.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UV = shutil.which("uv")

pytestmark = pytest.mark.skipif(UV is None, reason="uv is required to build and install a wheel")


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    build_dir = tmp_path_factory.mktemp("wheel")
    subprocess.run(
        [str(UV), "build", "--out-dir", str(build_dir), "--wheel"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    wheel = next(build_dir.glob("*.whl"))
    env_dir = tmp_path_factory.mktemp("env")
    subprocess.run(
        [str(UV), "venv", "--python", "3.12", str(env_dir)],
        check=True,
        capture_output=True,
    )
    python = env_dir / "bin" / "python"
    if not python.exists():  # Windows layout
        python = env_dir / "Scripts" / "python.exe"
    subprocess.run(
        [str(UV), "pip", "install", "--python", str(python), str(wheel), "--no-deps"],
        check=True,
        capture_output=True,
    )
    return python


def test_sdist_rebuilds_a_wheel_with_the_whole_skill(tmp_path: Path) -> None:
    """An sdist must carry the bundle, so a wheel built from it still has it.

    Building a wheel straight from the checkout would hide a missing sdist
    entry (the wheel's `force-include` reads `SKILL.md` and `references/` from
    the tree root). This builds the sdist, checks its members, then builds a
    wheel from the unpacked sdist and checks the skill files in that wheel.
    """

    references = sorted((ROOT / "references").glob("*.md"))
    sdist_dir = tmp_path / "sdist"
    subprocess.run(
        [str(UV), "build", "--out-dir", str(sdist_dir), "--sdist"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    sdist = next(sdist_dir.glob("*.tar.gz"))

    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    with tarfile.open(sdist) as archive:
        names = archive.getnames()
        archive.extractall(unpacked, filter="data")

    prefix = names[0].split("/", 1)[0]
    members = {name.removeprefix(prefix + "/") for name in names}
    assert "SKILL.md" in members
    for path in references:
        assert f"references/{path.name}" in members

    source_root = unpacked / prefix
    rebuilt_dir = tmp_path / "rebuilt"
    subprocess.run(
        [str(UV), "build", "--out-dir", str(rebuilt_dir), "--wheel"],
        cwd=source_root,
        check=True,
        capture_output=True,
    )
    rebuilt = next(rebuilt_dir.glob("*.whl"))
    with zipfile.ZipFile(rebuilt) as wheel:
        wheel_names = wheel.namelist()
    skill_files = [name for name in wheel_names if "/skill/" in name and not name.endswith("/")]
    assert len(skill_files) == len(references) + 1
    assert any(name.endswith("/skill/SKILL.md") for name in skill_files)
    assert any(name.endswith("/skill/references/windows.md") for name in skill_files)


def run(python: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }
    return subprocess.run(
        [str(python), "-m", "pro.ledin.media_import", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


def test_installed_cli_installs_a_resolving_bundle(
    installed_wheel: Path, tmp_path: Path
) -> None:
    neutral = tmp_path / "neutral"
    neutral.mkdir()
    destination = tmp_path / "agent" / "media-import"

    result = run(
        installed_wheel,
        ["install-skill", "--dest", str(destination), "--json"],
        cwd=neutral,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["destination"] == str(destination.resolve())
    assert "references/windows.md" in payload["files"]

    skill = destination / "SKILL.md"
    assert skill.is_file()
    references = sorted((destination / "references").glob("*.md"))
    assert len(references) == len(list((ROOT / "references").glob("*.md")))

    for path in [skill, *references]:
        text = path.read_text(encoding="utf-8")
        for raw in text.split("](")[1:]:
            target = raw.split(")", 1)[0].split()[0].split("#", 1)[0]
            if ":" in target or target.startswith("/"):
                continue
            assert (path.parent / target).is_file(), f"{path.name} -> {target}"


def test_installed_bundle_comes_from_the_wheel_not_the_checkout(
    installed_wheel: Path, tmp_path: Path
) -> None:
    probe = (
        "from pro.ledin.media_import import skill_bundle as s;"
        "print(s.bundle_root())"
    )
    result = subprocess.run(
        [str(installed_wheel), "-c", probe],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    root = Path(result.stdout.strip())
    assert root.is_dir()
    # Not the repository: the bundle was resolved from the installed package.
    assert ROOT not in root.parents
    assert "site-packages" in root.parts
    assert (root / "SKILL.md").is_file()


def test_installed_skill_reports_a_conflict_instead_of_clobbering(
    installed_wheel: Path, tmp_path: Path
) -> None:
    destination = tmp_path / "media-import"
    first = run(installed_wheel, ["install-skill", "--dest", str(destination)], cwd=tmp_path)
    assert first.returncode == 0, first.stderr

    (destination / "SKILL.md").write_text("# local edit\n", encoding="utf-8")
    second = run(installed_wheel, ["install-skill", "--dest", str(destination)], cwd=tmp_path)
    assert second.returncode == 3
    assert "--force" in second.stderr
    assert (destination / "SKILL.md").read_text(encoding="utf-8") == "# local edit\n"

    forced = run(
        installed_wheel,
        ["install-skill", "--dest", str(destination), "--force"],
        cwd=tmp_path,
    )
    assert forced.returncode == 0, forced.stderr
    assert (destination / "SKILL.md").read_text(encoding="utf-8") == (
        ROOT / "SKILL.md"
    ).read_text(encoding="utf-8")
