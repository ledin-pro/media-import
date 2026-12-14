"""Independent media stages, stage records, and completeness checking.

A media item is produced by up to two stages:

- ``asr``: speech transcription (audio, or the audio track of a video).
- ``frames``: sampled video frames and their OCR text (video only).

The stages are selected separately. A frames-only run must never call ASR, and
an ASR run must never sample frames. Stage records are cumulative: a successful
stage is retained for as long as the source hash is unchanged, even when it is
not selected in a later run. When the source hash changes, prior stage output is
not combined into the new version and the previous successful artifact is kept
until every requested stage for the new hash succeeds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import Config

STAGE_ASR = "asr"
STAGE_FRAMES = "frames"
STAGE_ORDER = (STAGE_ASR, STAGE_FRAMES)
STAGE_ORDER_SET = frozenset(STAGE_ORDER)

STATE_SUCCESSFUL = "successful"
STATE_SUCCESSFUL_EMPTY = "successful-empty"
STATE_NOT_REQUESTED = "not-requested"
STATE_FAILED = "failed"
STATE_INCOMPLETE = "incomplete"
STATE_UNKNOWN = "unknown"

SUCCESS_STATES = frozenset({STATE_SUCCESSFUL, STATE_SUCCESSFUL_EMPTY})
FAILURE_STATES = frozenset({STATE_FAILED, STATE_INCOMPLETE})
ALL_STATES = frozenset(
    {
        STATE_SUCCESSFUL,
        STATE_SUCCESSFUL_EMPTY,
        STATE_NOT_REQUESTED,
        STATE_FAILED,
        STATE_INCOMPLETE,
        STATE_UNKNOWN,
    }
)

VIDEO_EXTENSIONS = {".avi", ".mkv", ".mov", ".mp4", ".webm"}


def is_video_extension(extension: str) -> bool:
    return extension.casefold() in VIDEO_EXTENSIONS


def sort_stages(stages: list[str] | tuple[str, ...]) -> list[str]:
    """Return a stage selection in canonical order, ignoring unknown names."""

    selected = {str(name) for name in stages}
    return [name for name in STAGE_ORDER if name in selected]


def requested_stages(config: Config, item: Any) -> list[str]:
    """Return the stages this run should execute for one media item.

    ``frame_mode=none`` and a non-video source make the frame stage
    inapplicable, and a disabled provider makes ASR inapplicable. Selecting a
    stage that is not applicable does not fall back to another stage.
    """

    if item.kind != "media":
        return []
    stages: list[str] = []
    if STAGE_ASR in config.media_stages and config.transcription_provider != "off":
        stages.append(STAGE_ASR)
    if (
        STAGE_FRAMES in config.media_stages
        and is_video_extension(item.extension)
        and config.frame_mode != "none"
    ):
        stages.append(STAGE_FRAMES)
    return stages


def stage_state(record: dict[str, Any] | None) -> str:
    if not record:
        return STATE_UNKNOWN
    value = str(record.get("status", STATE_UNKNOWN))
    return value if value in ALL_STATES else STATE_UNKNOWN


def stage_record(
    state: str,
    *,
    source_sha256: str | None,
    **extra: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {"status": state, "source_sha256": source_sha256}
    record.update({key: value for key, value in extra.items() if value is not None})
    return record


def legacy_stage_records(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return stage records for a manifest item, deriving them if absent.

    A legacy item cannot prove which stages were requested, so its states are
    only ``unknown`` or a best-effort inference from fields it does carry.
    A derived state never makes a legacy item resumable: reuse additionally
    requires matching stage metadata for the same source hash.
    """

    existing = record.get("stages")
    if isinstance(existing, dict) and existing:
        return {
            str(name): dict(value)
            for name, value in existing.items()
            if str(name) in STAGE_ORDER_SET and isinstance(value, dict)
        }

    item_status = str(record.get("status", ""))
    source_hash = record.get("source_sha256")
    inferred: dict[str, dict[str, Any]] = {}

    events = record.get("events")
    if isinstance(events, list):
        text_events = sum(
            1 for event in events if isinstance(event, dict) and event.get("kind") == "text"
        )
        if item_status == "complete":
            state = STATE_SUCCESSFUL if text_events else STATE_SUCCESSFUL_EMPTY
        elif item_status == "partial":
            state = STATE_INCOMPLETE
        elif item_status in {"failed", "blocked", "conflict"}:
            state = STATE_FAILED
        else:
            state = STATE_UNKNOWN
        inferred[STAGE_ASR] = stage_record(state, source_sha256=source_hash, legacy=True)
    elif record.get("kind") == "media" and (
        record.get("transcription_provider") or item_status not in {"", "missing"}
    ):
        inferred[STAGE_ASR] = stage_record(
            STATE_UNKNOWN, source_sha256=source_hash, legacy=True
        )

    is_video_media = record.get("kind") == "media" and is_video_extension(
        Path(str(record.get("source_path", ""))).suffix
    )
    if is_video_media:
        if item_status == "complete" and "frame_count" in record:
            frame_count = int(record.get("frame_count") or 0)
            inferred[STAGE_FRAMES] = stage_record(
                STATE_SUCCESSFUL if frame_count else STATE_SUCCESSFUL_EMPTY,
                source_sha256=source_hash,
                frame_count=frame_count,
                legacy=True,
            )
        else:
            inferred[STAGE_FRAMES] = stage_record(
                STATE_UNKNOWN, source_sha256=source_hash, legacy=True
            )
    return inferred


def requested_stage_names(record: dict[str, Any]) -> list[str]:
    """Return the stages a stored record was asked to produce."""

    requested = record.get("requested_stages")
    if isinstance(requested, list) and requested:
        return sort_stages([str(name) for name in requested])
    stages = legacy_stage_records(record)
    return [name for name in STAGE_ORDER if name in stages]


def _same_hash(previous: dict[str, Any] | None, source_sha256: str | None) -> bool:
    if not previous:
        return False
    previous_hash = previous.get("source_sha256")
    return bool(previous_hash) and previous_hash == source_sha256


def _legacy_proven_success(stage: dict[str, Any] | None) -> bool:
    """Return whether a legacy stage provably produced a successful artifact.

    A legacy record cannot prove which stages were *requested*, but a
    successful legacy ASR stage is proven by the stored transcript events /
    provider: the speech text was produced and can be reused without rerunning
    ASR. The frame/OCR stage carries no such proof, so a legacy ``unknown``
    frame stage is never treated as reusable.
    """

    if not stage or not stage.get("legacy"):
        return False
    return stage_state(stage) in SUCCESS_STATES


def reusable_stages(
    previous: dict[str, Any] | None, source_sha256: str | None
) -> dict[str, dict[str, Any]]:
    """Return prior successful stages that survive an identical source hash.

    Explicitly recorded successes are always reusable. A legacy successful ASR
    stage (proven by stored transcript events) is also reused, so importing a
    legacy corpus does not needlessly rerun speech recognition.
    """

    if not previous or not _same_hash(previous, source_sha256):
        return {}
    stages = legacy_stage_records(previous)
    reusable: dict[str, dict[str, Any]] = {}
    for name, stage in stages.items():
        if stage_state(stage) not in SUCCESS_STATES:
            continue
        if stage.get("legacy") and not _legacy_proven_success(stage):
            continue
        reusable[name] = stage
    return reusable


def stage_action(
    name: str,
    *,
    requested_here: bool,
    same_hash: bool,
    prior: dict[str, Any] | None,
) -> str:
    prior_state = stage_state(prior)
    prior_reusable = (
        prior_state in SUCCESS_STATES
        and (
            not (prior or {}).get("legacy")
            or _legacy_proven_success(prior)
        )
    )
    if not requested_here:
        if prior_reusable or (prior and prior_state in SUCCESS_STATES):
            return "preserve" if same_hash else "discard"
        return "not-requested"
    if same_hash and prior_reusable:
        return "reuse"
    return "run"


def stage_plan(
    config: Config,
    item: Any,
    previous: dict[str, Any] | None,
) -> dict[str, Any]:
    """Describe what a run would do for one media item, without running it.

    The plan is reported by ``inspect`` and ``--dry-run`` so the requested and
    aggregate stage selections are visible before a real import.
    """

    requested = requested_stages(config, item)
    prior_stages = legacy_stage_records(previous) if previous else {}
    same_hash = _same_hash(previous, item.sha256)
    plan: dict[str, Any] = {
        "source_path": item.source_path,
        "source_sha256": item.sha256,
        "requested": requested,
        "aggregate": sort_stages(config.media_stages),
        "hash_changed": bool(previous and previous.get("source_sha256") and not same_hash),
        "previous_source_sha256": (previous or {}).get("source_sha256"),
        "stages": {},
    }
    for name in STAGE_ORDER:
        prior = prior_stages.get(name)
        plan["stages"][name] = {
            "requested": name in requested,
            "action": stage_action(
                name,
                requested_here=name in requested,
                same_hash=same_hash,
                prior=prior,
            ),
            "prior_status": stage_state(prior) if prior else None,
        }
    if STAGE_FRAMES in config.media_stages and not is_video_extension(item.extension):
        plan["not_applicable"] = {STAGE_FRAMES: "source is not a video"}
    elif STAGE_FRAMES in config.media_stages and config.frame_mode == "none":
        plan["not_applicable"] = {STAGE_FRAMES: "frame_mode=none"}
    if STAGE_ASR in config.media_stages and config.transcription_provider == "off":
        plan["not_applicable"] = {
            **plan.get("not_applicable", {}),
            STAGE_ASR: "transcription_provider=off",
        }
    return plan


def item_completeness(
    record: dict[str, Any],
    *,
    expected_stages: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Return strict per-stage completeness for one manifest item.

    Completeness is deliberately separate from integrity. Integrity proves the
    recorded artifacts are unmodified; completeness proves every requested stage
    reached a successful or successful-empty state for the recorded hash.
    """

    stages = legacy_stage_records(record)
    if expected_stages is None:
        expected = requested_stage_names(record)
    else:
        expected = sort_stages([str(name) for name in expected_stages])
    issues: list[str] = []
    per_stage: dict[str, Any] = {}
    for name in expected:
        stage = stages.get(name)
        if stage is None:
            issues.append(f"missing stage record: {name}")
            per_stage[name] = {"status": STATE_UNKNOWN, "ok": False}
            continue
        state = stage_state(stage)
        ok = state in SUCCESS_STATES
        per_stage[name] = {"status": state, "ok": ok}
        if not ok:
            suffix = " (legacy record)" if stage.get("legacy") else ""
            issues.append(f"stage {name} is {state}{suffix}")
    return {
        "ok": not issues,
        "expected_stages": list(expected),
        "stages": per_stage,
        "issues": issues,
    }


def completion_status(
    stages: dict[str, dict[str, Any]],
    *,
    expected: list[str],
) -> str:
    """Map per-stage outcomes to an overall item status.

    A requested-stage failure is ``failed``; a requested stage that did not
    fail outright but is not successful is ``partial``. Retained prior stages
    never hide a failure in a requested stage.
    """

    states = {name: stage_state(stages.get(name)) for name in expected}
    if any(state in FAILURE_STATES for state in states.values()):
        return "failed"
    if any(state not in SUCCESS_STATES for state in states.values()):
        return "partial"
    return "complete"


def stage_failure_codes(
    record: dict[str, Any],
    *,
    expected_stages: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return ``stage-failed`` codes for a stored record's failed stages."""

    stages = legacy_stage_records(record)
    if expected_stages is None:
        expected = requested_stage_names(record)
    else:
        expected = sort_stages([str(name) for name in expected_stages])
    codes: list[str] = []
    for name in expected:
        state = stage_state(stages.get(name))
        if state in FAILURE_STATES:
            codes.append(f"stage-{name}-{state}")
    return codes