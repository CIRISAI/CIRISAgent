"""One verified TLS context for the process, built off the event loop.

WHY. `httpx.AsyncClient()` builds a new `ssl.SSLContext` every time it is
constructed, HTTPS or not, and building one means reading and parsing the whole
CA bundle. That is file I/O and CPU on whichever thread constructs the client,
and the agent constructs its clients on the event loop: a stack dump from a
phone on 3.0.9 has the loop thread inside `httpx/_config.py
load_ssl_context_verify`, under `TelemetryExportScheduler.start`, during
startup. Every client the agent makes paid that again.

WHAT. `shared_ssl_context()` returns one context, built once and handed to
every client as `verify=`. `prepare_in_background()` builds it in a thread at
the start of `CIRISRuntime.initialize`, so the loop never builds it at all in
the ordinary case; a caller that asks before the thread is done waits for that
one build rather than starting a second.

TRUST IS UNCHANGED. The context is made by `httpx.create_ssl_context()` with
its defaults, the same call a client makes for itself when no `verify` is
passed: certificate verification on, hostname checking on, and the trust roots
httpx has always used here. Those are certifi's bundle, or `SSL_CERT_FILE` /
`SSL_CERT_DIR` when one is set. httpx read those two variables each time a
client was built; so that a value set later (a `.env` loaded after startup)
still takes effect, the context is rebuilt when either has changed.

Nothing here can turn verification off. A caller that needs a different trust
store builds its own context; it does not change this one.
"""

from __future__ import annotations

import logging
import os
import ssl
import threading
import time
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

_TRUST_ENV = ("SSL_CERT_FILE", "SSL_CERT_DIR")

_lock = threading.Lock()
_context: Optional[ssl.SSLContext] = None
_built_for: Optional[Tuple[str, ...]] = None


def _trust_env() -> Tuple[str, ...]:
    return tuple(os.environ.get(name, "") for name in _TRUST_ENV)


def _roots_description(env: Tuple[str, ...]) -> str:
    """Where httpx takes its roots from, for the log line. Mirrors httpx's own order."""
    for name, value in zip(_TRUST_ENV, env):
        if value:
            return f"{name}={value}"
    try:
        import certifi

        return f"certifi {certifi.where()}"
    except ImportError:
        return "httpx's default bundle"


def _build() -> ssl.SSLContext:
    import httpx

    # The defaults: verify=True, trust_env=True. Exactly what a client builds
    # for itself when it is given no `verify`.
    return httpx.create_ssl_context()


def shared_ssl_context() -> ssl.SSLContext:
    """The process's verified TLS context. Pass it as `verify=` to an httpx client.

    Built on first use if `prepare_in_background` has not finished; that one
    build blocks the caller, every later call returns at once.
    """
    global _context, _built_for
    env = _trust_env()
    context = _context
    if context is not None and _built_for == env:
        return context
    with _lock:
        if _context is None or _built_for != env:
            started = time.monotonic()
            built = _build()
            if built.verify_mode != ssl.CERT_REQUIRED or not built.check_hostname:
                # Not reachable through httpx's defaults; refuse rather than share it.
                raise RuntimeError("the shared TLS context must verify certificates and hostnames")
            _context, _built_for = built, env
            logger.info(
                "TLS trust roots loaded once for this process: %d CA certificates from %s, in %.0f ms on thread %s",
                built.cert_store_stats().get("x509_ca", 0),
                _roots_description(env),
                (time.monotonic() - started) * 1000,
                threading.current_thread().name,
            )
        return _context


def prepare_in_background() -> threading.Thread:
    """Build the shared context in a thread, so the event loop does not."""

    def _run() -> None:
        try:
            shared_ssl_context()
        except Exception as exc:  # noqa: BLE001 - a diagnostic thread must not die silently
            # The first client to ask builds it and sees the error itself.
            logger.warning("TLS context not prepared ahead of use: %s: %s", type(exc).__name__, exc)

    thread = threading.Thread(target=_run, name="tls-context", daemon=True)
    thread.start()
    return thread


def reset_for_tests() -> None:
    """Forget the built context. For tests only."""
    global _context, _built_for
    with _lock:
        _context, _built_for = None, None
