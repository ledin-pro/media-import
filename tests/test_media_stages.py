"""Targeted tests for independent media stages and completeness.

These cover the stage selector, stage records, frames-only ASR avoidance,
retention of prior success, source-hash changes, and strict validation.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from pro.ledin.media_import import cli
from pro.ledin.media_import.config import Config, ConfigError, load_config
from pro.ledin.media_import.inventory import SourceItem, inventory
from pro.ledin.media_import.manifest import load_manifest
from pro.ledin.media_import.media_stages import (
    STAGE_ASR,
    STAGE_FRAMES,
    STATE_FAILED,
    STATE_NOT_REQUESTED,
    STATE_SUCCESSFUL,
    STATE_SUCCESSFUL_EMPTY,
    completion_status,
    item_completeness,
    legacy_stage_records,
    requested_stages,
    stage_plan,
    stage_record,
)
from pro.ledin.media_import.sources import resolve_source
from pro.ledin.media_import.validate import validate_corpus


def _item(source_path: str, *, kind: str = "media", sha: str = "hash-a") -> SourceItem:
    return SourceItem(
        source_path=source_path,
        absolute_path=Path(source_path),
        source_uri=None,
        kind=kind,
        extension=Path(source_path).suffix,
        mime_type=None,
        size=None,
        mtime_ns=None,
        sha256=sha,
    )


def _config(tmp_path: Path, **kwargs) -> Config:
    return Config(
        source="source",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        **kwargs,
    )


# --------------------------------------------------------------- config / selector


def test_config_parses_media_stages_and_rejects_unknown(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": str(tmp_path / "vault"),
            "output_dir": "corpus",
            "media_stages": "frames",
        },
        environ={},
    )
    assert config.media_stages == ("frames",)

    with pytest.raises(ConfigError, match="Unsupported media stage"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": str(tmp_path / "vault"),
                "output_dir": "corpus",
                "media_stages": "audio",
            },
            environ={},
        )

    with pytest.raises(ConfigError, match="duplicate"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": str(tmp_path / "vault"),
                "output_dir": "corpus",
                "media_stages": "asr,asr",
            },
            environ={},
        )


def test_cli_selects_media_stages_alongside_only(tmp_path: Path) -> None:
    args = cli._parser().parse_args(
        [
            "import",
            "source",
            "--output-dir",
            str(tmp_path / "corpus"),
            "--only",
            "media",
            "--media-stages",
            "frames",
            "--dry-run",
        ]
    )
    assert cli._overrides(args)["media_stages"] == "frames"
    assert cli._parse_only(args.only) == {"media"}


def test_requested_stages_frames_only_never_selects_asr(tmp_path: Path) -> None:
    config = _config(tmp_path, media_stages=("frames",), frame_mode="text")
    assert requested_stages(config, _item("talk.mp4")) == [STAGE_FRAMES]


def test_requested_stages_asr_only_never_selects_frames(tmp_path: Path) -> None:
    config = _config(tmp_path, media_stages=("asr",))
    assert requested_stages(config, _item("talk.mp4")) == [STAGE_ASR]


def test_requested_stages_omits_inapplicable_stage(tmp_path: Path) -> None:
    config = _config(tmp_path, media_stages=("asr", "frames"), frame_mode="none")
    assert requested_stages(config, _item("talk.mp4")) == [STAGE_ASR]

    audio = _config(tmp_path, media_stages=("asr", "frames"))
    assert requested_stages(audio, _item("talk.mp3")) == [STAGE_ASR]


# ------------------------------------------------------------------- stage records


def test_legacy_complete_record_infers_successful_stages() -> None:
    record = {
        "kind": "media",
        "status": "complete",
        "source_path": "talk.mp4",
        "source_sha256": "hash-a",
        "events": [{"kind": "text", "text": "hello"}],
        "frame_count": 3,
        "transcription_provider": "gigaam",
    }
    stages = legacy_stage_records(record)
    assert stages[STAGE_ASR]["status"] == STATE_SUCCESSFUL
    assert stages[STAGE_FRAMES]["status"] == STATE_SUCCESSFUL
    assert stages[STAGE_ASR]["legacy"] is True


def test_legacy_empty_transcript_is_successful_empty() -> None:
    record = {
        "kind": "media",
        "status": "complete",
        "source_path": "talk.mp3",
        "events": [],
        "transcription_provider": "existing",
    }
    stages = legacy_stage_records(record)
    assert stages[STAGE_ASR]["status"] == STATE_SUCCESSFUL_EMPTY


def test_stage_plan_reports_reuse_preserve_and_run(tmp_path: Path) -> None:
    previous = {
        "kind": "media",
        "source_path": "talk.mp4",
        "source_sha256": "hash-a",
        "status": "complete",
        "requested_stages": ["asr", "frames"],
        "stages": {
            STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-a"),
            STAGE_FRAMES: stage_record(STATE_SUCCESSFUL_EMPTY, source_sha256="hash-a"),
        },
    }

    frames_only = stage_plan(
        _config(tmp_path, media_stages=("frames",)), _item("talk.mp4"), previous
    )
    assert frames_only["stages"][STAGE_FRAMES]["action"] == "reuse"
    assert frames_only["stages"][STAGE_ASR]["action"] == "preserve"

    changed = stage_plan(
        _config(tmp_path, media_stages=("frames",)),
        _item("talk.mp4", sha="hash-b"),
        previous,
    )
    assert changed["hash_changed"] is True
    assert changed["stages"][STAGE_FRAMES]["action"] == "run"
    assert changed["stages"][STAGE_ASR]["action"] == "discard"


def test_completion_status_surfaces_requested_failure() -> None:
    stages = {
        STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-a"),
        STAGE_FRAMES: stage_record(STATE_FAILED, source_sha256="hash-a"),
    }
    status = completion_status(stages, expected=[STAGE_ASR, STAGE_FRAMES])
    assert status == "failed"


def test_item_completeness_fails_on_not_requested_stage() -> None:
    record = {
        "kind": "media",
        "source_path": "talk.mp4",
        "source_sha256": "hash-a",
        "requested_stages": ["asr", "frames"],
        "stages": {
            STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-a"),
            STAGE_FRAMES: stage_record(STATE_NOT_REQUESTED, source_sha256="hash-a"),
        },
    }
    result = item_completeness(record)
    assert result["ok"] is False
    assert any("frames" in issue for issue in result["issues"])


# ------------------------------------------------------- stage runner behaviour


def _patch_routing(monkeypatch, config):
    monkeypatch.setattr(cli, "resolve_media_route", lambda *a, **k: config)


def test_frames_only_run_never_calls_asr(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    config = _config(tmp_path, media_stages=("frames",), frame_mode="text")

    def fail_media(*args, **kwargs):
        raise AssertionError("ASR must not run in a frames-only pass")

    monkeypatch.setattr(cli, "convert_media", fail_media)
    monkeypatch.setattr(cli, "recognize_picture", lambda *a, **k: {"text": "slide"})
    monkeypatch.setattr(
        cli,
        "convert_frames",
        lambda *a, **k: SimpleNamespace(
            document=object(),
            status="success",
            errors=[],
        ),
    )
    frames = [
        SimpleNamespace(
            kind="picture",
            event_id="#/pictures/0",
            item=object(),
            manifest_dict=lambda: {},
        )
    ]
    monkeypatch.setattr(cli, "iter_events", lambda document: iter(frames))

    text, details = cli._run_media_stages(
        _item("clip.mp4"), [], config, tmp_path / "corpus", None, None
    )

    assert details["stages"][STAGE_FRAMES]["status"] == STATE_SUCCESSFUL
    assert details["stages"][STAGE_ASR]["status"] == STATE_NOT_REQUESTED
    assert details["requested_stages"] == [STAGE_FRAMES]
    assert details["frame_count"] == 1
    assert "# clip" in text


def test_reuses_prior_asr_when_only_frames_requested(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path, media_stages=("frames",))
    previous = {
        "source_sha256": "hash-a",
        "requested_stages": ["asr", "frames"],
        "transcription_provider": "gigaam",
        "asr_events": [{"event_id": "t1", "kind": "text", "text": "kept words"}],
        "stages": {
            STAGE_ASR: stage_record(
                STATE_SUCCESSFUL, source_sha256="hash-a", transcription_provider="gigaam"
            ),
        },
    }
    monkeypatch.setattr(cli, "convert_media", lambda *a, **k: pytest.fail("ASR re-ran"))
    monkeypatch.setattr(cli, "recognize_picture", lambda *a, **k: {"text": ""})
    monkeypatch.setattr(
        cli,
        "convert_frames",
        lambda *a, **k: SimpleNamespace(document=object(), status="success", errors=[]),
    )
    monkeypatch.setattr(cli, "iter_events", lambda document: iter([]))

    text, details = cli._run_media_stages(
        _item("clip.mp4"),
        [],
        config,
        tmp_path / "corpus",
        previous,
        None,
    )

    assert "kept words" in text
    assert details["stages"][STAGE_ASR]["status"] == STATE_SUCCESSFUL


def test_legacy_proven_asr_is_reused_without_rerun_even_when_frames_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    """A legacy corpus with proven speech is reused end-to-end, no ASR rerun.

    The legacy record has *no* ``stages`` map and a frame stage whose state is
    unknowable. Because the stored transcript events prove the ASR stage
    succeeded, a frames-only pass must reuse that speech and never call the ASR
    backend, even though the frame/OCR stage remains unknown.
    """

    source = tmp_path / "source"
    source.mkdir()
    video = source / "lecture.mp4"
    video.write_bytes(b"video-bytes")
    config = Config(
        source=str(source),
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        media_stages=("frames",),
        frame_mode="text",
    )
    config.output_root.mkdir(parents=True)

    from pro.ledin.media_import.inventory import sha256_file

    source_hash = sha256_file(video)
    previous_output = config.output_root / "lecture.md"
    previous_output.write_text(
        '---\nimporter: "media-import"\n---\n\n# Lecture\n\nlegacy words\n',
        encoding="utf-8",
    )
    from pro.ledin.media_import.manifest import new_manifest, save_manifest

    manifest = new_manifest(config.public_dict(), {"kind": "directory", "path": str(source)})
    # Legacy shape: NO "stages" and NO "requested_stages" key.
    manifest["items"] = [
        {
            "source_path": "lecture.mp4",
            "source_sha256": source_hash,
            "kind": "media",
            "status": "complete",
            "transcription_provider": "gigaam",
            "output_path": "lecture.md",
            "output_sha256": sha256_file(previous_output),
            "events": [
                {"event_id": "t1", "kind": "text", "text": "legacy words", "track": None}
            ],
        }
    ]
    manifest_path = config.output_root / "manifest.json"
    save_manifest(manifest_path, manifest, config.output_root)

    # Prove the legacy ASR state is a proven success and reusable.
    from pro.ledin.media_import.media_stages import reusable_stages

    assert STAGE_ASR in reusable_stages(manifest["items"][0], source_hash)
    assert STAGE_FRAMES not in reusable_stages(manifest["items"][0], source_hash)

    # A frames-only run must reuse the legacy speech and never call ASR.
    monkeypatch.setattr(cli, "convert_media", lambda *a, **k: pytest.fail("ASR reran"))
    monkeypatch.setattr(cli, "recognize_picture", lambda *a, **k: {"text": ""})
    monkeypatch.setattr(
        cli,
        "convert_frames",
        lambda *a, **k: SimpleNamespace(document=object(), status="success", errors=[]),
    )
    monkeypatch.setattr(cli, "iter_events", lambda document: iter([]))
    monkeypatch.setattr(cli, "resolve_media_route", lambda *a, **k: config)
    monkeypatch.setattr(cli, "run_preflight", lambda *a, **k: [])

    cli._run_import(config, inventory(resolve_source(str(source))))

    artifact = config.output_root / "lecture.md"
    body = artifact.read_text(encoding="utf-8")
    assert "legacy words" in body, "legacy speech must survive a frames-only pass"
    record = load_manifest(manifest_path)["items"][0]
    assert record["stages"][STAGE_ASR]["status"] == STATE_SUCCESSFUL
    assert record["requested_stages"] == ["frames"]


def test_hash_change_discards_prior_stage_and_keeps_old_output(
    tmp_path: Path, monkeypatch
) -> None:
    config = _config(tmp_path, media_stages=("asr",))
    previous = {
        "source_sha256": "hash-old",
        "output_path": "clip.md",
        "output_sha256": "old-output",
        "requested_stages": ["asr", "frames"],
        "asr_events": [{"event_id": "t1", "kind": "text", "text": "old words"}],
        "stages": {
            STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-old"),
            STAGE_FRAMES: stage_record(STATE_SUCCESSFUL, source_sha256="hash-old"),
        },
    }
    monkeypatch.setattr(cli, "convert_media", lambda *a, **k: pytest.fail("must not reuse"))
    new_output = cli._media_output_path(
        _item("clip.mp4", sha="hash-new"),
        config,
        previous,
        "clip.md",
        tmp_path / "corpus",
        "hash-new",
    )
    # A changed hash never writes into the previous version's file.
    assert new_output.name != "clip.md"
    assert "hash-new" in new_output.name


def test_asr_failure_keeps_previous_artifact(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    audio = source / "talk.mp3"
    audio.write_bytes(b"audio")
    config = Config(
        source=str(source),
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        media_stages=("asr",),
    )
    config.output_root.mkdir(parents=True)
    artifact = config.output_root / "talk.md"
    artifact.write_text(
        '---\nimporter: "media-import"\n---\n\n# Talk\n\nprevious transcript\n',
        encoding="utf-8",
    )
    from pro.ledin.media_import.inventory import sha256_file
    from pro.ledin.media_import.manifest import new_manifest, save_manifest

    source_hash = sha256_file(audio)
    manifest = new_manifest(config.public_dict(), {"kind": "directory", "path": str(source)})
    manifest["items"] = [
        {
            "source_path": "talk.mp3",
            "source_sha256": source_hash,
            "kind": "media",
            "status": "partial",
            "output_path": "talk.md",
            "output_sha256": sha256_file(artifact),
            "requested_stages": ["asr"],
            "stages": {STAGE_ASR: stage_record(STATE_FAILED, source_sha256=source_hash)},
        }
    ]
    save_manifest(config.output_root / "manifest.json", manifest, config.output_root)
    original_bytes = artifact.read_bytes()

    def fail_convert(*args, **kwargs):
        raise RuntimeError("ASR backend blew up")

    monkeypatch.setattr(cli, "convert_media", fail_convert)
    monkeypatch.setattr(cli, "resolve_media_route", lambda *a, **k: config)
    monkeypatch.setattr(cli, "run_preflight", lambda *a, **k: [])

    cli._run_import(config, inventory(resolve_source(str(source))))

    assert artifact.read_bytes() == original_bytes
    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert record["status"] == "failed"
    assert record["retained_output_path"] == "talk.md"


def test_validate_flags_requested_stage_failure(tmp_path: Path) -> None:
    output = tmp_path / "corpus"
    output.mkdir()
    artifact = output / "clip.md"
    artifact.write_text(
        '---\nimporter: "media-import"\n---\n\n# Clip\n\nkept transcript\n',
        encoding="utf-8",
    )
    (output / "index.md").write_text("# Index", encoding="utf-8")
    (output / "catalog.md").write_text("# Catalog", encoding="utf-8")
    from pro.ledin.media_import.inventory import sha256_file
    from pro.ledin.media_import.manifest import new_manifest, save_manifest

    manifest = new_manifest({}, {})
    manifest["items"] = [
        {
            "source_path": "clip.mp4",
            "source_sha256": "hash-a",
            "kind": "media",
            "status": "failed",
            "output_path": "clip.md",
            "output_sha256": sha256_file(artifact),
            "requested_stages": ["asr", "frames"],
            "stages": {
                STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-a"),
                STAGE_FRAMES: stage_record(STATE_FAILED, source_sha256="hash-a"),
            },
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)

    result = validate_corpus(output)

    # Default: reported as incomplete but not a failure.
    assert result["status"] == "warning"
    assert result["ok"] is True
    assert result["integrity"]["ok"] is True
    assert result["completeness"]["ok"] is False
    assert any(
        entry["kind"] == "media-stage"
        for entry in result["completeness"]["incomplete"]
    )

    strict = validate_corpus(output, strict=True)
    assert strict["status"] == "failed"
    assert strict["ok"] is False
    assert any("incomplete" in error for error in strict["errors"])


def test_validate_does_not_rewrite_manifest(tmp_path: Path) -> None:
    output = tmp_path / "corpus"
    output.mkdir()
    artifact = output / "clip.md"
    artifact.write_text(
        '---\nimporter: "media-import"\n---\n\n# Clip\n\nwords\n',
        encoding="utf-8",
    )
    (output / "index.md").write_text("# Index", encoding="utf-8")
    (output / "catalog.md").write_text("# Catalog", encoding="utf-8")
    from pro.ledin.media_import.inventory import sha256_file
    from pro.ledin.media_import.manifest import new_manifest, save_manifest

    manifest = new_manifest({}, {})
    manifest["items"] = [
        {
            "source_path": "clip.mp4",
            "source_sha256": "hash-a",
            "kind": "media",
            "status": "complete",
            "output_path": "clip.md",
            "output_sha256": sha256_file(artifact),
            "requested_stages": ["asr"],
            "stages": {STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-a")},
        }
    ]
    manifest_path = output / "manifest.json"
    save_manifest(manifest_path, manifest, output)
    before = manifest_path.read_bytes()

    validate_corpus(output)

    assert manifest_path.read_bytes() == before, "read-only validation must not write the manifest"


def test_validate_clean_when_all_requested_stages_complete(tmp_path: Path) -> None:
    output = tmp_path / "corpus"
    output.mkdir()
    artifact = output / "clip.md"
    artifact.write_text(
        '---\nimporter: "media-import"\n---\n\n# Clip\n\nwords\n',
        encoding="utf-8",
    )
    (output / "index.md").write_text("# Index", encoding="utf-8")
    (output / "catalog.md").write_text("# Catalog", encoding="utf-8")
    from pro.ledin.media_import.inventory import sha256_file
    from pro.ledin.media_import.manifest import new_manifest, save_manifest

    manifest = new_manifest({}, {})
    manifest["items"] = [
        {
            "source_path": "clip.mp4",
            "source_sha256": "hash-a",
            "kind": "media",
            "status": "complete",
            "output_path": "clip.md",
            "output_sha256": sha256_file(artifact),
            "requested_stages": ["asr", "frames"],
            "stages": {
                STAGE_ASR: stage_record(STATE_SUCCESSFUL, source_sha256="hash-a"),
                STAGE_FRAMES: stage_record(STATE_SUCCESSFUL_EMPTY, source_sha256="hash-a"),
            },
        }
    ]
    save_manifest(output / "manifest.json", manifest, output)

    result = validate_corpus(output)

    assert result["status"] == "clean"


def test_inspect_reports_media_stage_plan(tmp_path: Path, monkeypatch, capsys) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "clip.mp4").write_bytes(b"video")
    monkeypatch.setattr(cli, "run_preflight", lambda config, items, for_import: [])

    result = cli.main(
        [
            "inspect",
            str(source),
            "--output-dir",
            str(tmp_path / "corpus"),
            "--media-stages",
            "frames",
            "--json",
        ]
    )

    assert result == 0
    import json

    report = json.loads(capsys.readouterr().out)
    plan = report["media_stage_plan"]
    assert plan["requested"] == ["frames"]
    assert plan["items"]["clip.mp4"]["requested"] == ["frames"]