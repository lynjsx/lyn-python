"""Which file a task or a listener is from: when the dev server loads that file again, it takes the earlier one out."""

from __future__ import annotations

import sys


def source() -> str:
    """The file whose top-level code runs now ("" when none does: a registration made while the app runs). A function
    of another file that registers something for it doesn't count: that file isn't the one that runs again."""
    frame = sys._getframe(1)
    while frame is not None and frame.f_code.co_name != "<module>":
        frame = frame.f_back  # type: ignore[assignment]
    return frame.f_code.co_filename if frame is not None else ""
