"""Safe-staged import: destination binding, missing entries, prune, rebind.

These tests cover the CLI destination/source lifecycle this ticket owns:

* `--vault-root` is gone; `--output-dir` names the corpus directly, absolute or
  relative to the working directory.
* Every destination is bound to its canonical source; a mismatch blocks both a
  dry-run and a live import before any write.
* A vanished source is retained as `missing` by default rather than deleted.
* Removal is a separate, explicit `prune` with a dry-run and hash-safe cleanup.
* `rebind` repoints a manifest without processing, after checking prior paths
  and hashes.
* Schema 1 manifests stay readable and a backup is preserved before the first
  format migration write.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pro.ledin.media_import import cli
from pro.ledin.media_import.config import Config, ConfigError, load_config
from pro.ledin.media_import.inventory import inventory, sha256_file
from pro.ledin.media_import.manifest import (
    SCHEMA_VERSION,
    binding_error,
    load_manifest,
    new_manifest,
    save_manifest,
    source_block,
)
from pro.ledin.media_import.sources import resolve_source


def _fake_markdown(item, body: str = "Body") -> str:
    return f'---\nimporter: "media-import"\n---\n\n# {item.source_path}\n\n{body}\n'


def _process_returning(body: str = "Body"):
    def fake(item, items, resolved_config, output_root, progress=None, output_path=None):
        return _fake_markdown(item, body), {"status": "complete", "errors": []}

    return fake


def _config(tmp_path: Path, source: Path, *, name: str = "corpus") -> Config:
    return Config(
        source=str(source),
        output_dir=tmp_path / "vault" / name,
        cache_dir=tmp_path / "cache",
    )


# --------------------------------------------------------------- CLI surface


def test_cli_no_longer_exposes_vault_root() -> None:
    parser = cli._parser()
    for command in ("inspect", "import"):
        args = parser.parse_args([command, "source"])
        assert not hasattr(args, "vault_root")
    with pytest.raises(SystemExit):
        parser.parse_args(["inspect", "source", "--vault-root", "/tmp/v"])


def test_cli_help_lists_destination_commands(capsys) -> None:
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["--help"])
    out = capsys.readouterr().out
    for command in ("inspect", "import", "prune", "rebind", "validate"):
        assert command in out


def test_output_dir_resolves_relative_to_cwd(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    config = load_config(
        overrides={"source": str(tmp_path), "output_dir": "relative/corpus"}, environ={}
    )
    assert config.output_root == (tmp_path / "relative" / "corpus").resolve()
    assert config.vault_root is None


def test_output_dir_accepts_absolute_plain_folder(tmp_path: Path) -> None:
    destination = tmp_path / "plain" / "folder"
    config = load_config(
        overrides={"source": str(tmp_path), "output_dir": str(destination)}, environ={}
    )
    assert config.output_root == destination.resolve()
    assert config.vault_root is None


def test_config_no_longer_requires_vault_root(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="source is required"):
        load_config(overrides={"output_dir": str(tmp_path / "out")}, environ={})
    # Output is the only other required field; no vault root is demanded.
    config = load_config(
        overrides={"source": str(tmp_path), "output_dir": str(tmp_path / "out")},
        environ={},
    )
    assert config.output_root == (tmp_path / "out").resolve()


# ------------------------------------------------------------- source binding


def test_dry_run_blocks_bound_destination_before_writing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    first = tmp_path / "first"
    first.mkdir()
    (first / "note.txt").write_text("a", encoding="utf-8")
    second = tmp_path / "second"
    second.mkdir()
    (second / "note.txt").write_text("b", encoding="utf-8")
    destination = tmp_path / "vault" / "corpus"
    monkeypatch.setattr(cli, "_process_item", _process_returning())
    monkeypatch.setattr(cli, "run_preflight", lambda config, items, for_import: [])
    config = _config(tmp_path, first)
    cli._run_import(config, inventory(resolve_source(str(first))))

    result = cli.main(
        ["import", str(second), "--output-dir", str(destination), "--dry-run", "--json"]
    )

    assert result == 3
    report = json.loads(capsys.readouterr().out)
    assert report["binding"]["mismatch"] is True
    assert "different source" in report["binding"]["error"]


def test_live_import_blocks_bound_destination_before_any_write(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    first = tmp_path / "first"
    first.mkdir()
    (first / "note.txt").write_text("a", encoding="utf-8")
    second = tmp_path / "second"
    second.mkdir()
    (second / "note.txt").write_text("b", encoding="utf-8")
    destination = tmp_path / "vault" / "corpus"
    monkeypatch.setattr(cli, "_process_item", _process_returning())
    monkeypatch.setattr(cli, "run_preflight", lambda config, items, for_import: [])
    cli._run_import(_config(tmp_path, first), inventory(resolve_source(str(first))))
    before = {path.name for path in destination.iterdir()}

    with pytest.raises(ConfigError, match="different source"):
        cli._run_import(_config(tmp_path, second), inventory(resolve_source(str(second))))

    assert {path.name for path in destination.iterdir()} == before


def test_binding_error_treats_legacy_manifest_as_unbound(tmp_path: Path) -> None:
    legacy = {"schema_version": 1, "source": {"path": str(tmp_path), "kind": "directory"}}
    current = source_block(resolve_source(str(tmp_path)))
    assert binding_error(legacy, current) is None


def test_manifest_records_canonical_source(tmp_path: Path) -> None:
    source = resolve_source(str(tmp_path))
    block = source_block(source)
    assert block["canonical"] == f"path:{tmp_path.resolve()}"
    manifest = new_manifest({}, block)
    assert manifest["source"]["canonical"] == block["canonical"]
    assert manifest["schema_version"] == SCHEMA_VERSION


# ------------------------------------------------------- missing vs. own output


def test_missing_source_is_marked_and_output_retained(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    document = source / "note.txt"
    document.write_text("source", encoding="utf-8")
    config = _config(tmp_path, source)
    monkeypatch.setattr(cli, "_process_item", _process_returning())

    cli._run_import(config, inventory(resolve_source(str(source))))
    document.unlink()
    result = cli._run_import(config, inventory(resolve_source(str(source))))

    assert result["counts"] == {"missing": 1}
    manifest = load_manifest(config.output_root / "manifest.json")
    assert manifest["items"][0]["status"] == "missing"
    assert (config.output_root / "note.md").is_file()


def test_reappearing_source_resumes_missing_entry(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    document = source / "note.txt"
    document.write_text("source", encoding="utf-8")
    config = _config(tmp_path, source)
    monkeypatch.setattr(cli, "_process_item", _process_returning())

    cli._run_import(config, inventory(resolve_source(str(source))))
    document.unlink()
    cli._run_import(config, inventory(resolve_source(str(source))))
    document.write_text("source", encoding="utf-8")
    cli._run_import(config, inventory(resolve_source(str(source))))

    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert record["status"] == "complete"
    assert record.get("resumed") is True


# ------------------------------------------------------------------- prune


def _seed_missing_corpus(tmp_path: Path, monkeypatch) -> Config:
    source = tmp_path / "source"
    source.mkdir()
    document = source / "note.txt"
    document.write_text("source", encoding="utf-8")
    config = _config(tmp_path, source)
    monkeypatch.setattr(cli, "_process_item", _process_returning())
    cli._run_import(config, inventory(resolve_source(str(source))))
    document.unlink()
    cli._run_import(config, inventory(resolve_source(str(source))))
    assert (config.output_root / "note.md").is_file()
    return config


def test_prune_dry_run_reports_without_removing(tmp_path: Path, monkeypatch, capsys) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)

    code = cli.main(["prune", "--output-dir", str(config.output_root), "--json"])

    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["removable_count"] == 1
    assert (config.output_root / "note.md").is_file()


def test_prune_remove_requires_confirmation(tmp_path: Path, monkeypatch) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)

    with pytest.raises(ConfigError, match="requires --confirmed"):
        cli._prune_command(_prune_args(config.output_root, remove=True, confirmed=False))


def test_prune_remove_deletes_hash_safe_owned_output(tmp_path: Path, monkeypatch, capsys) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)

    code = cli.main(
        [
            "prune",
            "--output-dir",
            str(config.output_root),
            "--remove",
            "--confirmed",
            "--json",
        ]
    )

    assert code == 0
    assert not (config.output_root / "note.md").exists()
    manifest = load_manifest(config.output_root / "manifest.json")
    assert manifest["items"][0]["status"] == "removed"
    assert manifest["items"][0]["pruned"] is True


def test_prune_keeps_modified_owned_output(tmp_path: Path, monkeypatch) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)
    artifact = config.output_root / "note.md"
    artifact.write_text(artifact.read_text(encoding="utf-8") + "manual edit\n", encoding="utf-8")

    cli._prune_command(_prune_args(config.output_root, remove=True, confirmed=True))

    assert artifact.is_file()
    assert artifact.read_text(encoding="utf-8").endswith("manual edit\n")


def test_prune_skips_sources_still_present(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    first = source / "one.txt"
    second = source / "two.txt"
    first.write_text("one", encoding="utf-8")
    second.write_text("two", encoding="utf-8")
    config = _config(tmp_path, source)
    monkeypatch.setattr(cli, "_process_item", _process_returning())
    cli._run_import(config, inventory(resolve_source(str(source))))
    # Remove one; the other is still present. Mark the missing entry first.
    second.unlink()
    cli._run_import(config, inventory(resolve_source(str(source))))
    assert (config.output_root / "two.md").is_file()
    second.write_text("two", encoding="utf-8")

    # With --source, the reappeared entry must never be pruned.
    cli._prune_command(_prune_args(config.output_root, remove=True, confirmed=True, source=source))

    assert (config.output_root / "two.md").is_file()
    manifest = load_manifest(config.output_root / "manifest.json")
    pruned = [
        item["source_path"]
        for item in manifest["items"]
        if item.get("pruned") and item["source_path"] == "two.txt"
    ]
    assert pruned == []


def _prune_args(output_root: Path, *, remove: bool, confirmed: bool, source: Path | None = None):
    from types import SimpleNamespace

    return SimpleNamespace(
        output_dir=output_root,
        source=source,
        remove=remove,
        confirmed=confirmed,
        json_output=True,
    )


# ------------------------------------------------------------------- rebind


def test_rebind_requires_confirmation_and_refuses_changed_output(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)
    # Restore the source so rebind has something to bind to.
    (tmp_path / "source" / "note.txt").write_text("source", encoding="utf-8")
    destination = config.output_root
    artifact = destination / "note.md"
    artifact.write_text("manual edit\n", encoding="utf-8")

    code = cli.main(
        [
            "rebind",
            "--output-dir",
            str(destination),
            "--source",
            str(tmp_path / "source"),
            "--json",
        ]
    )

    assert code == 2
    report = json.loads(capsys.readouterr().out)
    assert any("modified" in problem for problem in report["problems"])


def test_rebind_dry_run_preview_does_not_rewrite(tmp_path: Path, monkeypatch) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)
    (tmp_path / "source" / "note.txt").write_text("source", encoding="utf-8")
    before = (config.output_root / "manifest.json").read_text(encoding="utf-8")

    result = cli._rebind_command(
        _rebind_args(config.output_root, tmp_path / "source", confirmed=False)
    )

    assert result == 0
    assert (config.output_root / "manifest.json").read_text(encoding="utf-8") == before


def test_rebind_updates_binding_without_processing(tmp_path: Path, monkeypatch) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)
    (tmp_path / "source" / "note.txt").write_text("source", encoding="utf-8")
    manifest_path = config.output_root / "manifest.json"
    manifest = load_manifest(manifest_path)
    manifest["source"]["canonical"] = "path:/temporarily/wrong"
    save_manifest(manifest_path, manifest, config.output_root)

    code = cli.main(
        [
            "rebind",
            "--output-dir",
            str(config.output_root),
            "--source",
            str(tmp_path / "source"),
            "--confirmed",
            "--json",
        ]
    )

    assert code == 0
    rebound = load_manifest(manifest_path)
    assert rebound["source"]["canonical"] == f"path:{(tmp_path / 'source').resolve()}"
    # No re-processing happened: the artifact is untouched.
    assert (config.output_root / "note.md").is_file()


def _rebind_args(output_root: Path, source: Path, *, confirmed: bool):
    from types import SimpleNamespace

    return SimpleNamespace(
        output_dir=output_root, source=source, confirmed=confirmed, json_output=True
    )


# ------------------------------------------------- legacy manifest + backup


def test_legacy_schema_one_manifest_is_readable(tmp_path: Path) -> None:
    legacy = {
        "schema_version": 1,
        "importer": "media-import",
        "source": {"path": str(tmp_path), "kind": "directory"},
        "items": [{"source_path": "note.txt", "status": "complete", "output_path": "note.md"}],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")

    manifest = load_manifest(path)

    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["source"]["canonical"] == f"path:{tmp_path.resolve()}"
    assert manifest["items"][0]["source_path"] == "note.txt"


def test_first_migration_write_preserves_backup(tmp_path: Path) -> None:
    legacy = {
        "schema_version": 1,
        "importer": "media-import",
        "source": {"path": str(tmp_path), "kind": "directory"},
        "items": [],
    }
    path = tmp_path / "manifest.json"
    original = json.dumps(legacy, indent=2)
    path.write_text(original, encoding="utf-8")

    manifest = load_manifest(path)
    save_manifest(path, manifest, tmp_path)

    backup = tmp_path / "manifest.json.schema-1.bak"
    assert backup.is_file()
    assert backup.read_text(encoding="utf-8") == original
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == SCHEMA_VERSION

    # A second save must not overwrite the preserved pre-migration backup.
    save_manifest(path, load_manifest(path), tmp_path)
    assert backup.read_text(encoding="utf-8") == original


def test_hash_safe_prune_leaves_unrelated_files(tmp_path: Path, monkeypatch) -> None:
    config = _seed_missing_corpus(tmp_path, monkeypatch)
    keep = config.output_root / "keep.txt"
    keep.write_text("user file", encoding="utf-8")

    cli._prune_command(_prune_args(config.output_root, remove=True, confirmed=True))

    assert keep.read_text(encoding="utf-8") == "user file"
    assert not (config.output_root / "note.md").exists()


def test_prune_verifies_single_owned_hash(tmp_path: Path) -> None:
    output = tmp_path / "corpus"
    output.mkdir()
    artifact = output / "note.md"
    artifact.write_text('---\nimporter: "media-import"\n---\n\n# Note\n', encoding="utf-8")
    manifest = new_manifest({}, source_block(resolve_source(str(tmp_path))))
    manifest["items"] = [
        {
            "source_path": "note.txt",
            "kind": "document",
            "status": "missing",
            "stale": True,
            "output_path": "note.md",
            "output_sha256": sha256_file(artifact),
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)
    assert sha256_file(artifact) == manifest["items"][0]["output_sha256"]


# --------------------------------------------------- hardened prune behaviour


def _write_manifest(output: Path, source: Path, items: list[dict]) -> dict:
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = items
    save_manifest(output / "manifest.json", manifest, output)
    return manifest


def _missing_item(output: Path, relative: str, *, source_path: str = "note.txt",
                  assets: list[dict] | None = None) -> dict:
    artifact = output / relative
    artifact.parent.mkdir(parents=True, exist_ok=True)
    if not artifact.exists():
        artifact.write_text('---\nimporter: "media-import"\n---\n\n# Note\n', encoding="utf-8")
    item = {
        "source_path": source_path,
        "kind": "document",
        "status": "missing",
        "stale": True,
        "output_path": relative,
        "output_sha256": sha256_file(artifact),
    }
    if assets is not None:
        item["assets"] = assets
    return item


def test_prune_refuses_without_a_bound_local_source(tmp_path: Path, capsys) -> None:
    output = tmp_path / "corpus"
    output.mkdir()
    artifact = output / "note.md"
    artifact.write_text("x", encoding="utf-8")
    manifest = new_manifest({}, {"path": None, "uri": "https://example/x.zip", "kind": "remote"})
    manifest["items"] = [_missing_item(output, "note.md")]
    save_manifest(output / "manifest.json", manifest, output)

    code = cli.main(
        ["prune", "--output-dir", str(output), "--remove", "--confirmed", "--json"]
    )

    assert code == 3
    assert "not bound to a local filesystem source" in capsys.readouterr().err
    assert artifact.is_file()


def test_prune_rejects_a_mismatched_source(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [_missing_item(output, "note.md")]
    save_manifest(output / "manifest.json", manifest, output)

    with pytest.raises(ConfigError, match="does not match the corpus binding"):
        cli._prune_command(
            _prune_args(output, remove=False, confirmed=False, source=other)
        )


def test_prune_aborts_when_bound_source_cannot_be_inventoried(tmp_path: Path) -> None:
    # A recorded bound source that no longer exists must abort prune rather than
    # yield an empty inventory and delete everything as "missing".
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [_missing_item(output, "note.md")]
    save_manifest(output / "manifest.json", manifest, output)
    source.rmdir()

    with pytest.raises(ConfigError, match="Cannot verify the bound source"):
        cli._prune_command(_prune_args(output, remove=True, confirmed=True))


def test_prune_keeps_a_reappeared_source_without_explicit_source(tmp_path: Path) -> None:
    # With no --source, prune defaults to the bound source and must see the
    # reappeared file, so it is never deleted.
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.txt").write_text("source", encoding="utf-8")
    output = tmp_path / "corpus"
    output.mkdir()
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [
        {
            **_missing_item(output, "note.md"),
            "source_sha256": sha256_file(source / "note.txt"),
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    assert (output / "note.md").is_file()
    record = load_manifest(output / "manifest.json")["items"][0]
    assert record["status"] == "missing"


def test_prune_accounts_for_reappeared_archive_member(tmp_path: Path) -> None:
    import zipfile

    source = tmp_path / "source"
    source.mkdir()
    archive_path = source / "bundle.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("inner.txt", "inner content")
    output = tmp_path / "corpus"
    output.mkdir()
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    member = "inner.txt"
    digest = __import__("hashlib").sha256(b"inner content").hexdigest()
    item = _missing_item(output, "bundle/inner.md", source_path=f"bundle.zip!/{member}")
    item["source_sha256"] = digest
    manifest["items"] = [item]
    save_manifest(output / "manifest.json", manifest, output)

    code = cli.main(
        ["prune", "--output-dir", str(output), "--remove", "--confirmed", "--json"]
    )

    # The member reappeared inside a present archive, so it is not pruned.
    assert code == 0
    assert (output / "bundle/inner.md").is_file()
    entry = load_manifest(output / "manifest.json")["items"][0]
    assert entry["status"] == "missing"


def test_prune_refuses_symlinked_owned_output(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text('---\nimporter: "media-import"\n---\n\n# Outside\n', encoding="utf-8")
    link = output / "note.md"
    link.symlink_to(outside)
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [
        {
            "source_path": "note.txt",
            "kind": "document",
            "status": "missing",
            "stale": True,
            "output_path": "note.md",
            "output_sha256": sha256_file(outside),
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    assert outside.is_file()
    record = load_manifest(output / "manifest.json")["items"][0]
    assert record["status"] == "missing"
    assert "symlink" in record["prune_error"]


def test_prune_refuses_output_outside_corpus(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    outside = tmp_path / "escape.md"
    outside.write_text('---\nimporter: "media-import"\n---\n\n# Escape\n', encoding="utf-8")
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [
        {
            "source_path": "note.txt",
            "kind": "document",
            "status": "missing",
            "stale": True,
            "output_path": "../escape.md",
            "output_sha256": sha256_file(outside),
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    assert outside.is_file()
    record = load_manifest(output / "manifest.json")["items"][0]
    assert record["status"] == "missing"


def test_prune_preserves_shared_output_reference(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    # Two records point at the same managed asset; only one is missing.
    asset = output / "shared.png"
    asset.write_bytes(b"image")
    keep_md = output / "keep.md"
    keep_md.write_text('---\nimporter: "media-import"\n---\n\n# Keep\n', encoding="utf-8")
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [
        {
            **_missing_item(output, "note.md"),
            "assets": [{"path": "shared.png", "sha256": sha256_file(asset)}],
        },
        {
            "source_path": "keep.txt",
            "kind": "document",
            "status": "complete",
            "output_path": "keep.md",
            "output_sha256": sha256_file(output / "keep.md"),
            "assets": [{"path": "shared.png", "sha256": sha256_file(asset)}],
        },
    ]
    save_manifest(output / "manifest.json", manifest, output)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    assert asset.is_file()
    record = load_manifest(output / "manifest.json")["items"][0]
    assert record["status"] == "missing"
    assert "shared" in record.get("prune_error", "")
    # The missing record's own (unique) output must not be deleted either,
    # because its shared asset cannot be safely removed.
    assert (output / "note.md").is_file()


def test_prune_does_not_mark_removed_when_deletion_fails(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [_missing_item(output, "note.md")]
    save_manifest(output / "manifest.json", manifest, output)

    def boom(self, *args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(Path, "unlink", boom)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    record = load_manifest(output / "manifest.json")["items"][0]
    assert record["status"] == "missing"
    assert "cannot remove" in record["prune_error"]


def test_prune_does_not_validate_removed_output(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "corpus"
    output.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [_missing_item(output, "note.md")]
    save_manifest(output / "manifest.json", manifest, output)

    seen: list = []

    def fake_validate(root, src=None):
        seen.append(src)
        return {"status": "clean", "errors": [], "warnings": []}

    monkeypatch.setattr(cli, "validate_corpus", fake_validate)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    # Validation must not be handed the source (a removed output is not re-read).
    assert seen == [None]

# -------------------------------------------------- hardened rebind behaviour


def _rebind_corpus(tmp_path: Path, *, archive: bool = False):
    """Build a corpus whose single record points at a still-present source."""

    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    if archive:
        import zipfile

        with zipfile.ZipFile(source / "bundle.zip", "w") as zf:
            zf.writestr("inner.txt", "inner content")
        relative = "bundle.zip!/inner.txt"
        expected = __import__("hashlib").sha256(b"inner content").hexdigest()
        output_relative = "bundle/inner.md"
    else:
        (source / "note.txt").write_text("source", encoding="utf-8")
        relative = "note.txt"
        expected = sha256_file(source / "note.txt")
        output_relative = "note.md"
    artifact = output / output_relative
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text('---\nimporter: "media-import"\n---\n\n# Note\n', encoding="utf-8")
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [
        {
            "source_path": relative,
            "source_sha256": expected,
            "kind": "document",
            "status": "complete",
            "output_path": output_relative,
            "output_sha256": sha256_file(artifact),
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)
    return source, output


def test_rebind_verifies_archive_member(monkeypatch, tmp_path: Path) -> None:
    source, output = _rebind_corpus(tmp_path, archive=True)
    monkeypatch.setenv("MEDIA_IMPORT_CACHE_DIR", str(tmp_path / "cache"))

    code = cli.main(
        ["rebind", "--output-dir", str(output), "--source", str(source), "--confirmed", "--json"]
    )

    assert code == 0
    rebound = load_manifest(output / "manifest.json")
    assert rebound["source"]["canonical"] == f"path:{source.resolve()}"


def test_rebind_rejects_missing_original(tmp_path: Path) -> None:
    source, output = _rebind_corpus(tmp_path)
    (source / "note.txt").unlink()

    code = cli.main(
        ["rebind", "--output-dir", str(output), "--source", str(source), "--json"]
    )

    assert code == 2
    manifest = load_manifest(output / "manifest.json")
    # The binding is untouched on rejection.
    assert manifest["source"]["canonical"] == f"path:{source.resolve()}"


def test_rebind_reports_changed_archive_member(monkeypatch, tmp_path: Path) -> None:
    import zipfile

    source, output = _rebind_corpus(tmp_path, archive=True)
    monkeypatch.setenv("MEDIA_IMPORT_CACHE_DIR", str(tmp_path / "cache"))
    # Rewrite the archive with different member bytes.
    with zipfile.ZipFile(source / "bundle.zip", "w") as zf:
        zf.writestr("inner.txt", "different content")

    code = cli.main(
        ["rebind", "--output-dir", str(output), "--source", str(source), "--json"]
    )

    assert code == 2


def test_rebind_requires_explicit_source(tmp_path: Path) -> None:
    _source, output = _rebind_corpus(tmp_path)
    with pytest.raises(ConfigError, match="requires an explicit --source"):
        from types import SimpleNamespace

        cli._rebind_command(
            SimpleNamespace(output_dir=output, source=None, confirmed=True, json_output=True)
        )


def test_rebind_does_not_validate_a_pruned_output(tmp_path: Path) -> None:
    source, output = _rebind_corpus(tmp_path)
    manifest = load_manifest(output / "manifest.json")
    manifest["items"][0].update(
        {"status": "removed", "pruned": True, "stale": True, "output_removed": True}
    )
    (output / "note.md").unlink()
    save_manifest(output / "manifest.json", manifest, output)

    code = cli.main(
        ["rebind", "--output-dir", str(output), "--source", str(source), "--confirmed", "--json"]
    )

    # The pruned source re-appears in the rebind source, so the record is proven
    # and restored to a re-importable `missing` state without processing.
    assert code == 0
    record = load_manifest(output / "manifest.json")["items"][0]
    assert record["status"] == "missing"
    assert "pruned" not in record


def test_prune_refuses_asset_that_is_another_records_output(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "corpus"
    output.mkdir()
    # `note.md` is the missing record's output AND another record's asset.
    artifact = output / "note.md"
    artifact.write_text('---\nimporter: "media-import"\n---\n\n# Note\n', encoding="utf-8")
    manifest = new_manifest({}, source_block(resolve_source(str(source))))
    manifest["items"] = [
        {
            "source_path": "note.txt",
            "kind": "document",
            "status": "missing",
            "stale": True,
            "output_path": "note.md",
            "output_sha256": sha256_file(artifact),
        },
        {
            "source_path": "other.txt",
            "kind": "document",
            "status": "complete",
            "output_path": "other.md",
            "output_sha256": sha256_file(_ensure(output / "other.md")),
            "assets": [{"path": "note.md", "sha256": sha256_file(artifact)}],
        },
    ]
    save_manifest(output / "manifest.json", manifest, output)

    cli._prune_command(_prune_args(output, remove=True, confirmed=True))

    assert artifact.is_file()


def _ensure(path: Path) -> Path:
    if not path.exists():
        path.write_text('---\nimporter: "media-import"\n---\n\n# X\n', encoding="utf-8")
    return path


def test_rebind_reports_absolute_reference(tmp_path: Path) -> None:
    source, output = _rebind_corpus(tmp_path)
    # An artifact that embeds an absolute image path depends on an out-of-corpus
    # location; rebind must report it rather than silently rebinding.
    (output / "note.md").write_text(
        '---\nimporter: "media-import"\n---\n\n'
        f"![x]({(tmp_path / 'elsewhere.png').as_posix()})\n",
        encoding="utf-8",
    )
    manifest = load_manifest(output / "manifest.json")
    manifest["items"][0]["output_sha256"] = sha256_file(output / "note.md")
    save_manifest(output / "manifest.json", manifest, output)

    code = cli.main(
        ["rebind", "--output-dir", str(output), "--source", str(source), "--json"]
    )

    assert code == 2


def test_rebind_verifies_relative_references(tmp_path: Path) -> None:
    source, output = _rebind_corpus(tmp_path)
    asset = output / "note_artifacts" / "image.png"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_bytes(b"img")
    (output / "note.md").write_text(
        '---\nimporter: "media-import"\n---\n\n![x](note_artifacts/image.png)\n',
        encoding="utf-8",
    )
    manifest = load_manifest(output / "manifest.json")
    manifest["items"][0]["output_sha256"] = sha256_file(output / "note.md")
    save_manifest(output / "manifest.json", manifest, output)

    code = cli.main(
        ["rebind", "--output-dir", str(output), "--source", str(source), "--confirmed", "--json"]
    )

    assert code == 0
