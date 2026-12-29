"""Bound native scheduling hints to user-requested work in the macOS desktop host."""

from contextlib import contextmanager
import logging
import sys


_log = logging.getLogger(__name__)


@contextmanager
def user_initiated_activity(reason: str):
    """Keep a Cocoa job responsive while hidden without preventing idle system sleep.

    The host loads AppKit. A server or CLI must not initialize Cocoa here. Each
    worker owns its token so overlapping searches and builds can end independently.
    """
    foundation = sys.modules.get('Foundation') if 'AppKit' in sys.modules else None
    token = None
    if foundation is not None:
        try:
            process = foundation.NSProcessInfo.processInfo()
            token = process.beginActivityWithOptions_reason_(
                foundation.NSActivityUserInitiatedAllowingIdleSystemSleep, reason)
        except Exception:
            # Bridge failures must not leave a queued map waiting for its worker.
            _log.debug("Could not start macOS activity for %s", reason, exc_info=True)
    try:
        yield
    finally:
        if token is not None:
            try:
                process.endActivity_(token)
            except Exception:
                # Preserve the job result or the original exception from its body.
                _log.warning("Could not finish macOS activity for %s", reason, exc_info=True)
