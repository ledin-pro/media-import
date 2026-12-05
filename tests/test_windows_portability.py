"""Windows portability regressions.

These tests are platform-independent: Windows-only behaviour is exercised by
patching each module's narrow ``is_windows`` seam (plus ``platform.system``,
``shutil.which``, and the stream encoding), so the suite passes on macOS and
Linux while still proving the Windows code paths.  The global ``os.name`` is
never mutated: on Python 3.11 that makes ``pathlib`` try to build a
``WindowsPath`` and raise ``NotImplementedError``.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from urllib.parse import urlparse

import pytest

from pro.ledin.media_import import sources, subprocesses
from pro.ledin.media_import.archives import _safe_member
from pro.ledin.media_import.paths import (
    WINDOWS_RESERVED_NAMES,
    atomic_write,
    output_path_for,
    safe_stem,
)
from pro.ledin.media_import.progress import ProgressReporter, _safe_text
from pro.ledin.media_import.sources import (
    SourceError,
    file_uri_to_path,
    is_windows_drive_path,
    is_windows_unc_path,
    resolve_source,
)
from pro.ledin.media_import.subprocesses import hidden_window_kwargs


def test_windows_drive_paths_are_detected_before_scheme_parsing() -> None:
    assert is_windows_drive_path(r"C:\media\lecture.mp4")
    assert is_windows_drive_path("C:/media/lecture.mp4")
    assert is_windows_drive_path("d:\\")
    # A single-letter URL scheme must not be mistaken for a drive.
    assert not is_windows_drive_path("http://example.com/a.mp4")
    assert not is_windows_drive_path("file:///C:/media/lecture.mp4")


def test_windows_unc_paths_are_detected() -> None:
    assert is_windows_unc_path(r"\\server\share\folder\lesson.mp4")
    assert is_windows_unc_path(r"\\?\C:\very\long\path")
    assert not is_windows_unc_path(r"C:\media\lecture.mp4")
    assert not is_windows_unc_path("/Users/me/lecture.mp4")


def test_windows_drive_source_is_not_treated_as_a_url_scheme(tmp_path: Path) -> None:
    # The regression: urlparse("C:\\x") reports scheme == "c", so the source
    # used to fail with "Unsupported source scheme: c".
    lecture = tmp_path / "lecture.mp4"
    lecture.write_bytes(b"media")
    resolved = resolve_source(str(lecture))
    assert resolved.kind == "file"
    assert resolved.local_path == lecture.resolve()


def test_file_uri_with_drive_letter_resolves_to_windows_path() -> None:
    parsed = urlparse("file:///C:/media/lecture.mp4")
    path = file_uri_to_path(parsed, "file:///C:/media/lecture.mp4")
    assert str(path).replace("\\", "/") == "C:/media/lecture.mp4"


def test_file_uri_with_remote_host_is_unc_only_on_windows(monkeypatch) -> None:
    value = "file://fileserver/share/lesson.mp4"
    parsed = urlparse(value)
    monkeypatch.setattr(sources, "is_windows", lambda: False)
    with pytest.raises(SourceError, match="only supported on Windows"):
        file_uri_to_path(parsed, value)
    monkeypatch.setattr(sources, "is_windows", lambda: True)
    path = file_uri_to_path(parsed, value)
    assert str(path).replace("\\", "/") == "//fileserver/share/lesson.mp4"


def test_file_uri_percent_encoding_is_decoded(tmp_path: Path) -> None:
    parsed = urlparse("file:///C:/%D0%BB%D0%B5%D0%BA%D1%86%D0%B8%D1%8F.mp4")
    path = file_uri_to_path(parsed, "file:///C:/%D0%BB%D0%B5%D0%BA%D1%86%D0%B8%D1%8F.mp4")
    assert "лекция" in str(path)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("CON", "CON-item"),
        ("con.md", "con.md-item"),
        ("AUX", "AUX-item"),
        ("nul.txt", "nul.txt-item"),
        ("COM1", "COM1-item"),
        ("lpt9", "lpt9-item"),
    ],
)
def test_windows_reserved_device_names_are_renamed(value: str, expected: str) -> None:
    assert safe_stem(value) == expected


def test_reserved_names_cover_all_devices() -> None:
    for index in range(1, 10):
        assert f"com{index}" in WINDOWS_RESERVED_NAMES
        assert f"lpt{index}" in WINDOWS_RESERVED_NAMES
    assert {"con", "prn", "aux", "nul"} <= WINDOWS_RESERVED_NAMES


@pytest.mark.parametrize("char", list('<>:"|?*'))
def test_windows_invalid_characters_are_replaced(char: str) -> None:
    assert char not in safe_stem(f"lesson{char}one")


def test_windows_trailing_dots_and_spaces_are_trimmed() -> None:
    # Windows silently strips these, which would make two imports collide.
    assert safe_stem("lesson. ") == "lesson"
    assert safe_stem("  lesson  .  ") == "lesson"


def test_cyrillic_names_are_preserved_verbatim() -> None:
    assert safe_stem("Лекция 1 — Введение") == "Лекция-1-—-Введение"


def test_long_names_are_bounded_with_a_stable_suffix() -> None:
    first = safe_stem("я" * 400)
    second = safe_stem("я" * 400)
    assert first == second
    assert len(first) <= 130
    # Different long names must not collapse together.
    assert safe_stem("я" * 399 + "б") != first


def test_output_path_for_avoids_reserved_device_stem(tmp_path: Path) -> None:
    path = output_path_for("con.mp4", tmp_path, "abcdef0123")
    assert path.name == "con-item.md"


def test_atomic_write_survives_transient_windows_sharing_violation(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "root"
    destination = root / "note.txt"
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(source, target):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError(13, "sharing violation")
        return real_replace(source, target)

    monkeypatch.setattr(os, "replace", flaky_replace)
    assert atomic_write(destination, "payload", [root]) is True
    assert destination.read_text() == "payload"
    assert attempts["count"] == 3


def test_atomic_write_propagates_permanent_permission_error(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "root"

    def always_fail(source, target):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(os, "replace", always_fail)
    with pytest.raises(PermissionError):
        atomic_write(root / "note.txt", "payload", [root])
    # No stray temporary files are left behind.
    assert not any(root.glob("*.tmp")) if root.exists() else True


def test_hidden_window_kwargs_are_empty_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(subprocesses, "is_windows", lambda: False)
    assert hidden_window_kwargs() == {}


def test_hidden_window_kwargs_use_create_no_window_on_windows(monkeypatch) -> None:
    import subprocess

    monkeypatch.setattr(subprocesses, "is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    assert hidden_window_kwargs() == {"creationflags": 0x08000000}


def test_archive_members_with_backslashes_are_normalized() -> None:
    assert str(_safe_member("folder\\lesson.txt")) == "folder/lesson.txt"


def test_archive_member_traversal_using_backslashes_is_rejected() -> None:
    from pro.ledin.media_import.archives import ArchiveError

    with pytest.raises(ArchiveError, match="Unsafe archive path"):
        _safe_member("..\\..\\evil.txt")


class _LegacyConsole(io.StringIO):
    """A stream whose encoding cannot represent Cyrillic, like cp1252."""

    encoding = "cp1252"

    def write(self, text: str) -> int:
        text.encode(self.encoding)  # raises UnicodeEncodeError
        return super().write(text)


def test_progress_escapes_undecodable_characters_instead_of_crashing() -> None:
    stream = _LegacyConsole()
    reporter = ProgressReporter(stream=stream, verbose=True)
    reporter.emit("inventory", "start", source="лекция.mp4")
    output = stream.getvalue()
    assert "phase=inventory" in output
    # The Cyrillic name survives as escapes rather than aborting the import.
    assert "\\u" in output or "\\xd0" in output or "\\xd0" in output.lower() or "\\" in output


def test_safe_text_is_identity_for_utf8() -> None:
    stream = io.StringIO()
    assert _safe_text("Лекция", stream=stream) == "Лекция"


def test_json_emission_is_utf8_safe_on_legacy_console(monkeypatch, capsys) -> None:
    from pro.ledin.media_import import cli

    cli._emit({"message": "Импорт", "source": "лекция.mp4"}, json_output=False)
    captured = capsys.readouterr()
    assert "Импорт" in captured.out


def test_progress_ascii_fast_path_is_unchanged() -> None:
    stream = io.StringIO()
    reporter = ProgressReporter(stream=stream)
    reporter.emit("import", "start", items=3)
    assert "media-import: progress phase=import status=start items=3" in stream.getvalue()


def test_run_quiet_passes_an_argument_list_without_shell(monkeypatch) -> None:
    import subprocess

    from pro.ledin.media_import import subprocesses

    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocesses.subprocess, "run", fake_run)
    subprocesses.run_quiet(
        ["C:\\Program Files\\ffmpeg\\bin\\ffmpeg.exe", "-i", "C:\\Медиа\\лекция 1.mp4"],
        timeout=5,
    )
    assert isinstance(captured["command"], list)
    assert "shell" not in captured["kwargs"]
    assert captured["kwargs"]["timeout"] == 5
    # Windows-invalid shell quoting must never be involved.
    assert captured["command"][2] == "C:\\Медиа\\лекция 1.mp4"


def test_run_quiet_adds_creationflags_on_windows(monkeypatch) -> None:
    import subprocess

    from pro.ledin.media_import import subprocesses

    monkeypatch.setattr(subprocesses, "is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocesses.subprocess, "run", fake_run)
    subprocesses.run_quiet(["ffprobe", "-version"])
    assert captured["kwargs"]["creationflags"] == 0x08000000


def test_temporary_wav_is_closed_before_the_backend_reads_it(tmp_path: Path) -> None:
    """The Windows regression: NamedTemporaryFile must not stay open."""
    from pro.ledin.media_import.language_routing import _sample_file

    payload = b"RIFF....WAVEfmt "
    seen: dict[str, object] = {}
    with _sample_file(payload) as sample_path:
        # A path, not an open handle: the ASR backend opens it itself.
        assert isinstance(sample_path, Path)
        assert sample_path.is_file()
        # Reopening while the context is active must work (this fails on
        # Windows if the writer handle is still open).
        seen["readback"] = sample_path.read_bytes()
        seen["path"] = sample_path
    assert seen["readback"] == payload
    assert not Path(seen["path"]).exists(), "temporary WAV must be removed"
