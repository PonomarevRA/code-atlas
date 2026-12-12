"""Keep a native desktop search responsive while the user works in another app."""

from contextlib import contextmanager
import sys


@contextmanager
def interactive_search():
    """Scope a macOS activity to one in-flight search, preserving idle system sleep.

    Only the Cocoa host loads AppKit. Servers and CLI tools must never initialize
    a GUI framework to serve a request. Scheduling support is optional.
    """
    foundation = sys.modules.get('Foundation') if 'AppKit' in sys.modules else None
    activity = None
    if foundation is not None:
        try:
            process = foundation.NSProcessInfo.processInfo()
            activity = process.beginActivityWithOptions_reason_(
                foundation.NSActivityUserInitiatedAllowingIdleSystemSleep, 'Code Atlas search')
        except (AttributeError, RuntimeError):
            pass
    try:
        yield
    finally:
        if activity is not None:
            process.endActivity_(activity)
