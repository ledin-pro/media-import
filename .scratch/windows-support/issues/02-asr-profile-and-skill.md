# 02: ASR calibration and skill installation

**What to build:** Install the skill with its references and verify first-run calibration and reuse of the selected per-machine language branch.

**Blocked by:** 01: Native Windows import.

**Status:** resolved

- [x] Verify a clean skill installation resolves all references.
- [x] Verify read-only discovery, saved profile reuse, and explicit overrides using public data or existing evidence and tests.
- [x] Leave the production profile unchanged without separate approval.

## Answer

The skill is now a first-class installable artifact, not something a user has to
copy by hand from a checkout.

### What changed

- `media-import install-skill --dest <dir>` copies `SKILL.md` and every file in
  `references/` into an agent skill directory. It verifies each relative link
  resolves inside the bundle before writing, is idempotent on re-run, and
  refuses to overwrite a locally edited file unless given `--force`
  (`src/pro/ledin/media_import/skill_bundle.py`, `cli.py`).
- The wheel and sdist now ship the bundle (`[tool.hatch.build.targets.wheel.force-include]`
  and `[tool.hatch.build.targets.sdist]`), so the installed skill matches the
  installed CLI. The packaged copy under
  `pro/ledin/media_import/skill/` is authoritative; the checkout is only a
  fallback for editable installs.
- `SKILL.md` and `README.md` document the install command; the old
  hand-copy instruction stays valid and points at the command.

### Verification

All checks ran on macOS against the ticket tip plus this change; no native
Windows runtime was re-run here.

- `pytest -q` in the CI dependency set: **299 passed** (was 277). New coverage:
  `tests/test_skill_bundle.py` (14) and `tests/test_skill_wheel_install.py` (3)
  for install, plus 5 new profile/workflow tests in `tests/test_asr_profile.py`.
- `ruff check src tests` (0.11.13, exact CI command): **All checks passed**.
- `mypy src/pro/ledin/media_import` (1.15.0, exact CI command): **Success, 29
  files**.
- **Clean wheel install, real evidence:** built the wheel, installed it with
  `--no-deps` into a fresh venv, and ran `install-skill` from a neutral working
  directory. The installed bundle resolved from
  `.../site-packages/pro/ledin/media_import/skill`, not the checkout, and all 9
  references plus `SKILL.md` were written and resolve their relative links.
  `sdist` and the wheel rebuilt from it each contain the same 10 files.
- **Broken link is caught, not installed:** `verify_bundle` rejects a bundle
  whose link target is missing (`test_bundle_reports_a_broken_link_instead_of_installing_it`).
- **Every documented command exists:** a test scans `media-import …` lines in
  `SKILL.md` and all references and asserts each subcommand and flag is accepted
  by the real parser, so the docs cannot drift from the CLI.

### Read-only discovery, reuse, overrides

- First-run discovery is a pure read: `asr-profile status` and `check` leave the
  whole user tree byte-and-mtime identical, create no profile directory, and do
  not import `torch` (`test_discovery_leaves_the_whole_user_tree_untouched`).
- Save-then-import reuse and explicit-override precedence are now exercised end
  to end through the CLI and routing seam
  (`test_saved_profile_is_reused_by_later_imports`,
  `test_explicit_override_bypasses_the_saved_profile_on_import`).
- Scoped writes stay scoped: `--profile-dir` writes only there and leaves the
  environment/default profile directory absent
  (`test_profile_commands_leave_the_users_default_directory_untouched`).

### Production profile left unchanged

No profile was written to this user's real profile directory; every test and
probe used `tmp_path`, `--profile-dir`, or a throwaway venv. The existing
`~/.agents/skills/media-import` install was not modified. Host-profile evidence
from the reference Windows host (fresh CPU profile, `other` branch selected,
uncertain-language fallback, no production profile saved) is recorded in
`scripts/MXL-WIN.md` on the evidence branch; that report is ticket 03's and was
not edited here.

### Integration closure

- Merged `ticket/windows-skill` (`210e066`) into `integration/windows-support`
  with `--no-ff` at `d4ad454` (first parent `db9790a`).
- Verified **300 passed** on macOS with CPython 3.12.13 and the test-only
  dependency set from `.github/workflows/test.yml`, in a fresh temporary venv
  (`python -m pytest -q --no-header`). This includes the clean wheel install and
  temporary profile discovery, save/reuse, and explicit override tests. The
  existing Python 3.14 project venv run gave 299 passed and one failure at the
  `torch`-absent assertion; the supported CI-style environment passed it.
- `uv build` built the sdist and a wheel from it. Both contained `SKILL.md` and
  all nine references, byte-for-byte identical to the checkout. The wheel test
  verified that the installed CLI resolves its bundle from `site-packages` and
  that every relative link in the temporary installation resolves.
- No live agent skill install or production ASR profile was modified, and no
  Windows runtime was re-run for this merge.

### Scope note

`scripts/` was not touched (ticket 03). No push, PyPI publish, PR, or release.
