"""Notifier protocol."""
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class NotificationResult:
    ok: bool
    ts: str | None = None
    error: str | None = None


@runtime_checkable
class Notifier(Protocol):
    def send(self, offer, extras: dict | None = None) -> NotificationResult:
        ...
