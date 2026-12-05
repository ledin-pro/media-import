# 01: Native Windows import

**What to build:** Integrate the existing Windows port so users can install the wheel and import from native PowerShell with the existing corpus contract.

**Blocked by:** None (can start immediately).

**Status:** resolved

- [x] Preserve and review the existing port on the integration branch.
- [x] Verify wheel installation, CLI, corpus and manifest compatibility, native paths, and regressions.
- [x] Record tested prerequisites and unsupported routes without claiming parity.

## Answer

Integrated as merge commit `c3181db`. The acceptance checks draw on two distinct sets of evidence:

- The existing [native PowerShell qualification](../../../scripts/MXL-WIN.md#native-route-checks)
  records a fresh native venv install of the reviewed wheel, clean validation of imported video
  and frame assets, and an inspect-to-resume run through a `file://` URI with spaces and Cyrillic.
  The earlier native source suite recorded 274 passes and one documented upstream OCR skip.
- The macOS checks below cover the ticket tip (`84f217b`), including the clean wheel smoke and 277
  passing tests in the CI dependency set. Neither the ticket tip nor the merge was rerun on Windows.
  These checks close ticket 01; they do not replace candidate qualification or release gates.

Base confirmed: `ticket/windows-native` started at `7ca7a69` (the qualified port snapshot); no
re-port was done. Verification ran on macOS (the only host available to this agent); the native
Windows runtime itself was not re-run here and is not claimed. Evidence below is CI-relevant,
clean-install evidence plus platform-independent Windows-path regressions.

### What the port already provided (verified, not changed)

- Windows drive/UNC paths and `file://` URIs (incl. `file:///C:/…` and remote-host UNC gated to
  Windows) resolve without urlparse treating `C:` as a scheme — `tests/test_windows_portability.py`.
- Windows-safe filenames: reserved device names (`CON`, `LPT1`, …), `<>:"|?*`, trailing dots/spaces,
  bounded multibyte length, Cyrillic preserved — `paths.safe_stem`.
- Atomic writes retry transient `PermissionError` (sharing violation) and leave no `*.tmp` behind —
  `paths.atomic_write`.
- Subprocesses never use `shell=True` and pass argument lists, adding `CREATE_NO_WINDOW` on Windows —
  `subprocesses.run_quiet`.
- The ASR temp WAV is written/closed before the backend reopens it (Windows cannot reopen an open
  `NamedTemporaryFile`) — `language_routing._sample_file`.
- `format-video` (→ resemblyzer → webrtcvad C-extension) is intentionally dropped; `format-audio`
  supplies ASR + frame sampling, diarization disabled — `tests/test_packaging.py`.
- MSVC runtime absence is a preflight *warning*, ebook OCR on Windows is a fail-closed *error* with an
  actionable message and `referenced`/`skip` remain usable — `tests/test_environment.py`.

### Fixes in this ticket (CI-relevant to clean install)

1. `.github/workflows/test.yml` `lint` job was **red on the tip** with the pinned `ruff==0.11.13`
   (reproduced in a fresh Python 3.12 env): 2× `UP038` (`isinstance(..., (list, tuple))` /
   `(int, float)`) and 2× `I001` (import order in `tests/test_ebook_documents.py`). Fixed in
   `config.py`, `markdown.py`, `test_ebook_documents.py`. Behaviour is unchanged; `UP038` is style
   only, so the accompanying tests document previously-untested branches rather than fix a bug.
2. `test` job skipped 8 `tests/test_docling_media.py` tests (incl. Windows-relevant Hugging Face cache
   behaviour) under `--no-deps`. Added pure-Python `huggingface_hub>=0.20` to the test-only libraries
   so they run. Suite now runs with **0 skips** in the CI dependency set.

### Commands and results (final tree)

- `ruff check src tests` (ruff 0.11.13, exact CI command): **All checks passed**.
- `mypy src/pro/ledin/media_import` (mypy 1.15.0, exact CI command): **Success, 28 files**.
- `pytest -q` in the main `.venv`: **277 passed** (was 275; +2 new regressions).
- Fresh clean clone (no sibling checkouts), `uv venv` + `-e . --no-deps` + CI test-only libs,
  `pytest -q`: **277 passed, 0 skipped**.
- `uv build --wheel`; `uv pip install <wheel> --no-deps`; `import pro.ledin.media_import` →
  `0.3.0`; `media-import --help` → OK.
- `uv pip compile … --python-platform x86_64-pc-windows-msvc --python-version 3.12`:
  no `webrtcvad`/`resemblyzer`/`librosa`; `whisper-s2t-reborn==1.8.0` present (compiler-free graph).
- `uv lock --check`: consistent.
- End-to-end CLI smoke (main `.venv`, real docling): `inspect` → `import --dry-run` →
  `import --confirmed` → `validate --source` on a Cyrillic/spaced path (`Заметка 1.txt`) wrote
  `Заметка-1.md`, `index.md`, `catalog.md`, `manifest.json`; `validate` returned `status: clean`.

### Tested prerequisites (qualification observation, not re-run here)

Windows 11 x64, Python 3.12.16, FFmpeg/ffprobe 8.1.2 on `PATH`, MSVC 2015-2022 x64 redistributable;
native PowerShell (WSL not accepted as evidence). No C++ Build Tools needed for the new graph.

### Unsupported / unqualified routes (no parity claim)

- Ebook image policy `ocr` on Windows: blocked by the `pro-ledin-docling-ebook` 0.2.x checkpoint
  writer (only 0.2.0 verified broken; rest of the line unqualified). Use `referenced`/`skip`.
- Legacy Office (`.doc/.ppt/.xls`) requires LibreOffice `soffice`; not qualified on Windows here.
- Image / scanned-PDF / video-frame OCR and ebook OCR need separate Windows qualification.
- GPU acceleration is not a default or shipped route (CPU is the Windows default); the
  DirectCompute experiment is not integrated.
- Only Windows 11 x64 / Python 3.12 was exercised; other versions/architectures are not claimed.

## Comments

### Follow-up: Python 3.11 CI failure

PR #2 (run `47494028153`) failed on Ubuntu and macOS with Python 3.11:
`NotImplementedError: cannot instantiate 'WindowsPath'` also caused a pytest
`INTERNALERROR` during failure reporting. Windows jobs passed. The tests patched
`os.name` globally to `nt`, so `pathlib.Path` selected `WindowsPath` even though
Python 3.11 had cached its Windows flavour as unsupported at import time.

The local fix (`580c774`, included in the `28e6786` ticket tip) adds module-local
`is_windows()` helpers in `environment.py` and `sources.py` and uses them for
MSVC preflight/probing and remote `file://` URI handling. The tests now patch
those helpers or the existing `subprocesses.is_windows()` helper instead of
changing `os.name`. The fix commit records 277 passing tests on Python 3.11,
3.12, and 3.13 with the exact CI dependencies, plus 277 on the local 3.14 venv;
Ruff 0.11.13 and mypy 1.15.0 passed. These were local checks, not a CI rerun.
Ticket 01 remains resolved.
