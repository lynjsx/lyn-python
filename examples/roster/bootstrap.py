"""Bootstrap entrypoint for ShiftGrid Hospital Roster (auto-seeds SQLite on boot)."""

from __future__ import annotations

from roster_store import RosterStore

RosterStore.init_db()

__all__ = ["RosterStore"]
