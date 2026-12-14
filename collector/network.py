"""Request-scoped choices and counters shared by workers and legacy rounds."""

import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Policy:
    client: str = "default"
    route: str = "default"
    timeout_seconds: int | None = None
    retries: int | None = None


@dataclass
class Activity:
    policy: Policy = field(default_factory=Policy)
    probe: bool = False
    started: float = field(default_factory=time.monotonic)
    requests: int = 0
    status: int | None = None
    size: int = 0
    reason: str | None = None
    host: str | None = None
    paths: set[str] = field(default_factory=set)

    def summary(self):
        return {
            "requests": self.requests,
            "elapsed_ms": round((time.monotonic() - self.started) * 1000),
            "status": self.status,
            "bytes": self.size,
            "paths": sorted(self.paths),
            "host": self.host,
            "reason": self.reason,
        }


_current = ContextVar[Activity | None]("network_activity", default=None)


_board_policy = ContextVar[Policy | None]("board_policy", default=None)


@contextmanager
def board_policy(policy):
    token = _board_policy.set(policy)
    try:
        yield
    finally:
        _board_policy.reset(token)


def effective():
    activity = current()
    return _board_policy.get() or (activity.policy if activity else Policy())


def current():
    return _current.get()


@contextmanager
def using(policy, *, probe=False):
    activity = Activity(policy, probe)
    token = _current.set(activity)
    try:
        yield activity
    finally:
        _current.reset(token)


def subpool():
    """The address and credentials stay in server configuration."""
    raw = os.getenv("HOT_PROXY_URL")
    if not raw:
        import config

        raw = getattr(config, "PROXIES", {}).get("subpool")
    try:
        p = urlsplit(raw) if raw and isinstance(raw, str) else None
        if (
            p
            and p.scheme == "http"
            and p.hostname
            and p.port
            and p.path in ("", "/")
            and not p.query
            and not p.fragment
        ):
            return p
    except ValueError:
        pass
    return None
