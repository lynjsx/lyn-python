"""Bootstrap entrypoint for BayaniCoop Member Portal (auto-seeds SQLite on boot)."""

from __future__ import annotations

from coop_store import CoopStore

CoopStore.init_db()

__all__ = ["CoopStore"]
