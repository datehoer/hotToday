"""Request-scoped choices and counters shared by workers and legacy rounds."""

import os
import threading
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


class DirectSession:
    """One idle curl handle per run. Never close a borrowed handle on task cancellation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.idle = None
        self.closed = False

    @contextmanager
    def borrow(self, factory, host, addresses, options):
        key = (host, frozenset(addresses))
        with self.lock:
            idle, self.idle = self.idle, None
        if idle and idle[0] != key:
            idle[1].close()
            idle = None
        client = idle[1] if idle else factory(trust_env=False, use_thread_local_curl=False, curl_options=options)
        try:
            client.curl_options = options
            yield client
            client.cookies.clear()
            with self.lock:
                if not self.closed and self.idle is None:
                    self.idle = (key, client)
                    client = None
        finally:
            if client is not None:
                client.close()

    def close(self):
        with self.lock:
            self.closed = True
            idle, self.idle = self.idle, None
        if idle:
            idle[1].close()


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
    retry_reasons: dict[str, int] = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)
    session: DirectSession = field(default_factory=DirectSession, repr=False)

    def record(self, **fields):
        # A large feed or redirect chain must not make the stored run unbounded.
        if len(self.attempts) < 128:
            self.attempts.append(fields)

    def summary(self):
        return {
            "requests": self.requests,
            "elapsed_ms": round((time.monotonic() - self.started) * 1000),
            "status": self.status,
            "bytes": self.size,
            "paths": sorted(self.paths),
            "retry_reasons": self.retry_reasons.copy(),
            "attempts": list(self.attempts),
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
        activity.session.close()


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
