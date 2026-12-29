"""Keep a native desktop search responsive while the user works in another app."""

from .desktop_activity import user_initiated_activity


def interactive_search():
    """Limit the native activity to a single in-flight search."""
    return user_initiated_activity('Code Atlas search')
