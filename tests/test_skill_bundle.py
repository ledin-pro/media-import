"""The installed agent skill: a self-contained SKILL.md plus its references.

A Python wheel installs the CLI, not the skill. `media-import install-skill`
copies the packaged bundle into an agent's skill directory, and the installed
copy must resolve every relative link from its own directory rather than from
the source checkout.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import pytest

from pro.ledin.media_import import cli, skill_bundle
from pro.ledin.media_import.skill_bundle import SkillBundleError

ROOT = Path(__file__).resolve().parent.parent


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def relative_markdown_links(text: str) -> list[str]:
    return [
        target
        for target in skill_bundle.relative_links(text)
        if target.endswith(".md")
    ]


# ------------------------------------------------------------- bundle contents


def test_checkout_bundle_holds_the_skill_and_every_reference() -> None:
    root = skill_bundle.bundle_root()
    references = sorted(path.name for path in (root / "references").glob("*.md"))
    assert (root / "SKILL.md").is_file()
    assert "windows.md" in references
    assert references == sorted(path.name for path in (ROOT / "references").glob("*.md"))


def test_every_link_in_the_bundle_resolves_within_the_bundle() -> None:
    root = skill_bundle.bundle_root()
    # The integrity gate itself: no broken link may reach an installed copy.
    skill_bundle.verify_bundle(root)
    for path in [root / "SKILL.md", *sorted((root / "references").glob("*.md"))]:
        for target in relative_markdown_links(read(path)):
            assert (path.parent / target).is_file(), f"{path.name} -> {target}"


def test_bundle_reports_a_broken_link_instead_of_installing_it(tmp_path: Path) -> None:
    broken = tmp_path / "bundle"
    (broken / "references").mkdir(parents=True)
    (broken / "SKILL.md").write_text(
        "# Media Import\n\nRead [routes](references/missing.md).\n", encoding="utf-8"
    )
    with pytest.raises(SkillBundleError, match="references/missing.md"):
        skill_bundle.verify_bundle(broken)


def synthetic_bundle(root: Path, links: str) -> Path:
    """A minimal bundle whose SKILL.md carries the given link markdown."""

    (root / "references").mkdir(parents=True)
    (root / "references" / "routing.md").write_text("# Routing\n", encoding="utf-8")
    (root / "SKILL.md").write_text(f"# Skill\n\n{links}\n", encoding="utf-8")
    return root


def use_bundle(monkeypatch, root: Path) -> None:
    monkeypatch.setattr(skill_bundle, "_packaged_root", lambda: root)
    monkeypatch.setattr(skill_bundle, "_checkout_root", lambda: None)


def test_bundle_links_must_name_a_distributed_file(tmp_path: Path, monkeypatch) -> None:
    # A file that exists beside the bundle is still not part of what gets
    # installed, so a link to it would break in the installed copy.
    root = synthetic_bundle(tmp_path / "bundle", "Read [notes](notes.txt).")
    (root / "notes.txt").write_text("local only\n", encoding="utf-8")
    use_bundle(monkeypatch, root)
    with pytest.raises(SkillBundleError, match="notes.txt"):
        skill_bundle.verify_bundle(root)


def test_bundle_links_cannot_climb_out_of_the_bundle(tmp_path: Path, monkeypatch) -> None:
    root = synthetic_bundle(tmp_path / "bundle", "Read [secret](../outside.md).")
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")
    use_bundle(monkeypatch, root)
    with pytest.raises(SkillBundleError, match="outside.md"):
        skill_bundle.verify_bundle(root)


def test_bundle_links_allow_anchors_and_external_urls(tmp_path: Path, monkeypatch) -> None:
    root = synthetic_bundle(
        tmp_path / "bundle",
        "\n".join(
            [
                "- [jump](#first-import)",
                "- [web](https://example.com/windows)",
                "- [mail](mailto:someone@example.com)",
                "- [routes](references/routing.md#branches)",
            ]
        ),
    )
    use_bundle(monkeypatch, root)
    skill_bundle.verify_bundle(root)
    assert skill_bundle.relative_links("[jump](#first-import)") == []
    assert skill_bundle.relative_links("[routes](references/routing.md#branches)") == [
        "references/routing.md"
    ]


def test_install_rejects_a_symlinked_destination(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    skill_bundle.install_skill(bundle)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(SkillBundleError, match="symbolic link|reparse"):
        skill_bundle.install_skill(link)
    assert sorted(path.name for path in outside.iterdir()) == []


def test_install_rejects_a_symlinked_bundle_file(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "checkout"
    shutil.copytree(ROOT / "references", source / "references")
    shutil.copyfile(ROOT / "SKILL.md", source / "SKILL.md")
    use_bundle(monkeypatch, source)
    (source / "references" / "routing.md").unlink()
    secret = tmp_path / "secret.md"
    secret.write_text("private\n", encoding="utf-8")
    (source / "references" / "routing.md").symlink_to(secret)

    with pytest.raises(SkillBundleError, match="symbolic link|reparse"):
        skill_bundle.install_skill(tmp_path / "destination")


def test_install_rejects_a_destination_file_that_is_a_symlink(tmp_path: Path) -> None:
    destination = tmp_path / "media-import"
    skill_bundle.install_skill(destination)
    secret = tmp_path / "secret.md"
    secret.write_text("private\n", encoding="utf-8")
    target = destination / "references" / "routing.md"
    target.unlink()
    target.symlink_to(secret)

    with pytest.raises(SkillBundleError, match="symbolic link|reparse"):
        skill_bundle.install_skill(destination, force=True)
    assert secret.read_text(encoding="utf-8") == "private\n"


def test_replacement_of_a_file_goes_through_atomic_write(tmp_path: Path, monkeypatch) -> None:
    destination = tmp_path / "media-import"
    skill_bundle.install_skill(destination)
    (destination / "references" / "routing.md").write_text("edited\n", encoding="utf-8")

    calls: list[Path] = []
    original = skill_bundle.atomic_write

    def recording(path, content, roots):
        calls.append(path)
        return original(path, content, roots)

    monkeypatch.setattr(skill_bundle, "atomic_write", recording)
    skill_bundle.install_skill(destination, force=True)
    assert destination / "references" / "routing.md" in calls

    # No temporary or backup files are left behind.
    names = sorted(path.name for path in destination.rglob("*") if path.is_file())
    assert not any(name.endswith(".tmp") for name in names)


# -------------------------------------------------------------- clean install


def test_install_into_a_clean_directory_resolves_every_link(tmp_path: Path) -> None:
    destination = tmp_path / "skills" / "media-import"
    result = skill_bundle.install_skill(destination)

    installed_skill = destination / "SKILL.md"
    assert installed_skill.is_file()
    assert result.destination == destination.resolve()
    assert result.written
    assert set(result.written) | set(result.unchanged) == set(result.files)
    assert "references/windows.md" in result.files

    # Resolution is relative to the installed directory, not the checkout.
    for path in [installed_skill, *sorted((destination / "references").glob("*.md"))]:
        for target in relative_markdown_links(read(path)):
            assert (path.parent / target).is_file()
    assert read(installed_skill) == read(ROOT / "SKILL.md")


def test_reinstall_is_idempotent(tmp_path: Path) -> None:
    destination = tmp_path / "media-import"
    first = skill_bundle.install_skill(destination)
    second = skill_bundle.install_skill(destination)
    assert first.written
    assert second.written == []
    assert set(second.unchanged) == set(first.files)


def test_install_refuses_to_overwrite_a_different_file(tmp_path: Path) -> None:
    destination = tmp_path / "media-import"
    skill_bundle.install_skill(destination)
    edited = destination / "references" / "routing.md"
    edited.write_text("locally edited\n", encoding="utf-8")

    with pytest.raises(SkillBundleError, match="references/routing.md"):
        skill_bundle.install_skill(destination)
    assert read(edited) == "locally edited\n"


def test_force_replaces_a_local_edit(tmp_path: Path) -> None:
    destination = tmp_path / "media-import"
    skill_bundle.install_skill(destination)
    edited = destination / "references" / "routing.md"
    edited.write_text("locally edited\n", encoding="utf-8")

    result = skill_bundle.install_skill(destination, force=True)
    assert "references/routing.md" in result.written
    assert read(edited) == read(ROOT / "references" / "routing.md")


def test_install_writes_nothing_outside_the_destination(tmp_path: Path) -> None:
    destination = tmp_path / "nested" / "media-import"
    before = sorted(
        path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()
    )
    assert before == []
    skill_bundle.install_skill(destination)
    written = sorted(
        path.relative_to(destination)
        for path in destination.rglob("*")
        if path.is_file()
    )
    assert written == sorted(Path(name) for name in skill_bundle.bundle_files())


def test_missing_bundle_points_at_a_reinstall(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(skill_bundle, "_packaged_root", lambda: None)
    monkeypatch.setattr(skill_bundle, "_checkout_root", lambda: None)
    with pytest.raises(SkillBundleError, match="Reinstall"):
        skill_bundle.bundle_root()


# ------------------------------------------------------------------- CLI flow


def test_cli_installs_the_bundle_and_reports_files(tmp_path: Path, capsys) -> None:
    destination = tmp_path / "media-import"
    code = cli.main(["install-skill", "--dest", str(destination), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["destination"] == str(destination.resolve())
    assert "references/windows.md" in payload["files"]
    assert (destination / "SKILL.md").is_file()


def test_cli_reports_a_conflict_with_exit_three(tmp_path: Path, capsys) -> None:
    destination = tmp_path / "media-import"
    assert cli.main(["install-skill", "--dest", str(destination)]) == 0
    (destination / "SKILL.md").write_text("# edited\n", encoding="utf-8")
    capsys.readouterr()

    code = cli.main(["install-skill", "--dest", str(destination)])
    assert code == 3
    assert "--force" in capsys.readouterr().err
    assert (destination / "SKILL.md").read_text(encoding="utf-8") == "# edited\n"


# ---------------------------------------------------------- documented commands


def documented_commands() -> list[tuple[str | None, list[str]]]:
    """(subcommand, flags) pairs printed in the skill and its references."""

    text = "\n".join(
        read(path)
        for path in [ROOT / "SKILL.md", *sorted((ROOT / "references").glob("*.md"))]
    )
    found: list[tuple[str | None, list[str]]] = []
    for line in text.splitlines():
        for fragment in line.split("`"):
            tokens = fragment.split()
            if "media-import" not in tokens:
                continue
            index = tokens.index("media-import")
            rest = [token for token in tokens[index + 1 :] if not token.startswith("#")]
            command = rest[0] if rest and not rest[0].startswith("-") else None
            flags = [
                token.split("=", 1)[0]
                for token in rest
                if token.startswith("--")
            ]
            found.append((command, flags))
    return found


def parser_options() -> dict[str | None, set[str]]:
    """Accepted option strings per documented command path.

    A nested subcommand's options are also accepted under its parent, because
    `media-import asr-profile status --json` is one documented command line.
    """

    parser = cli._parser()
    options: dict[str | None, set[str]] = {None: _option_strings(parser)}

    def walk(current: argparse.ArgumentParser, ancestors: tuple[str | None, ...]) -> None:
        for action in current._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for name, child in action.choices.items():
                for key in (name, *ancestors):
                    options.setdefault(key, set()).update(_option_strings(child))
                walk(child, (name, *ancestors))

    walk(parser, (None,))
    return options


def _option_strings(parser: argparse.ArgumentParser) -> set[str]:
    strings: set[str] = set()
    for action in parser._actions:
        strings.update(action.option_strings)
    return strings


def test_every_documented_media_import_command_exists() -> None:
    options = parser_options()
    commands = documented_commands()
    assert commands, "no media-import commands found in the skill docs"
    for command, flags in commands:
        assert command in options, f"documented subcommand {command!r} is not in the CLI"
        for flag in flags:
            assert flag in options[command], (
                f"documented flag {flag!r} is not accepted by {command!r}"
            )


def test_skill_documents_how_to_install_itself() -> None:
    text = read(ROOT / "SKILL.md")
    assert "media-import install-skill --dest" in text


def test_installed_copy_is_independent_of_the_checkout(tmp_path: Path) -> None:
    destination = tmp_path / "isolated" / "media-import"
    skill_bundle.install_skill(destination)
    copied = tmp_path / "copy-of-install"
    shutil.copytree(destination, copied)
    for path in [copied / "SKILL.md", *sorted((copied / "references").glob("*.md"))]:
        for target in relative_markdown_links(read(path)):
            assert (path.parent / target).is_file()
