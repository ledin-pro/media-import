from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any, TextIO

# Windows legacy code pages (cp1252, cp866, cp437) cannot encode many valid
# path and transcript characters. A failed print() would abort an otherwise
# successful import, so unsupported characters are escaped instead.
_ESCAPE_ERRORS = "backslashreplace"


def _safe_text(text: str, *, stream: TextIO | None = None) -> str:
    """Return `text` encodable by the destination stream.

    On a UTF-8 console this is an identity operation. On a legacy Windows code
    page it escapes only the characters that code page cannot represent, so
    progress reporting never crashes the import.
    """

    target = stream if stream is not None else sys.stderr
    encoding = getattr(target, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
        return text
    except (LookupError, UnicodeEncodeError):
        return text.encode(encoding, _ESCAPE_ERRORS).decode(encoding, "replace")


def _value(value: Any, *, stream: TextIO | None = None) -> str:
    text = str(value)
    if text and all(char.isalnum() or char in "._:/-" for char in text):
        return _safe_text(text, stream=stream)
    return _safe_text(json.dumps(text, ensure_ascii=False), stream=stream)


@dataclass
class ProgressReporter:
    enabled: bool = True
    verbose: bool = False
    stream: TextIO = field(default_factory=lambda: sys.stderr)
    interval_seconds: float = 5.0
    _last_emit: dict[str, float] = field(default_factory=dict)

    def emit(self, phase: str, status: str, *, detail: bool = False, **fields: Any) -> None:
        if not self.enabled or (detail and not self.verbose):
            return
        values = [f"phase={phase}", f"status={status}"]
        values.extend(
            f"{key}={_value(value, stream=self.stream)}" for key, value in fields.items()
        )
        message = _safe_text(f"media-import: progress {' '.join(values)}", stream=self.stream)
        print(message, file=self.stream, flush=True)

    def periodic(self, key: str, phase: str, status: str, **fields: Any) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        last = self._last_emit.get(key, 0.0)
        if self.verbose or now - last >= self.interval_seconds:
            self._last_emit[key] = now
            self.emit(phase, status, **fields)
