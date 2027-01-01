"""Process shutdown and signal-handling utilities.

Provides a safe ``install_shutdown_handlers`` helper that wires ``SIGTERM`` and
``SIGINT`` to an idempotent cleanup callback without breaking pytest, worker
threads, or multi-threaded Flask test clients.
"""

from __future__ import annotations

import logging
import signal
import threading
from typing import Callable, Iterable

logger = logging.getLogger("traffic.shutdown")


def _default_signals() -> tuple[int, ...]:
    sigs: list[int] = []
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            sigs.append(sig)
    return tuple(sigs)


def install_shutdown_handlers(
    callback: Callable[[], object] | object,
    *,
    signals: Iterable[int] | None = None,
    chain: bool = True,
) -> Callable[[], None]:
    """Install signal handlers that trigger *callback* on shutdown signals.

    Parameters
    ----------
    callback:
        A zero-argument callable or an object exposing a ``stop()`` method.
    signals:
        Signal numbers to handle. Defaults to ``(SIGTERM, SIGINT)`` when
        available on the platform.
    chain:
        If True, invokes any previous callable Python signal handler after
        running *callback*.

    Returns
    -------
    Callable[[], None]
        An idempotent ``restore()`` function that restores the previous signal
        handlers. If called from a non-main thread, no handlers are modified
        and a no-op ``restore()`` function is returned.
    """
    stop_fn = callback if callable(callback) else getattr(callback, "stop", None)
    if stop_fn is None or not callable(stop_fn):
        raise TypeError("callback must be callable or provide a stop() method")

    if threading.current_thread() is not threading.main_thread():
        logger.debug("skipping signal handler installation outside main thread")
        return lambda: None

    target_signals = tuple(signals) if signals is not None else _default_signals()
    previous: dict[int, object] = {}
    restored = False
    restore_lock = threading.Lock()

    def _make_handler(prev_handler):
        def _handle(signum, frame):
            try:
                sig_name = signal.Signals(signum).name
            except Exception:
                sig_name = str(signum)
            logger.info("received signal %s; initiating graceful shutdown", sig_name)
            try:
                stop_fn()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("shutdown callback raised on %s: %s", sig_name, exc)
            if chain and callable(prev_handler):
                prev_handler(signum, frame)

        return _handle

    for sig in target_signals:
        try:
            prev = signal.getsignal(sig)
            signal.signal(sig, _make_handler(prev))
            previous[sig] = prev
        except (OSError, ValueError, RuntimeError) as exc:  # pragma: no cover - platform specific
            logger.debug("could not install handler for signal %s: %s", sig, exc)

    def restore() -> None:
        nonlocal restored
        with restore_lock:
            if restored:
                return
            restored = True
            if threading.current_thread() is not threading.main_thread():
                return
            for sig, prev in previous.items():
                try:
                    signal.signal(sig, prev)
                except (OSError, ValueError, RuntimeError):  # pragma: no cover
                    pass

    return restore
