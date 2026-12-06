"""Temporary interface for the boundary-presence mechanism.

Lane P2 replaces this stub with the real implementation.
"""


class PresenceRefused(Exception):
    """A boundary presence check refused the requested action."""


def available() -> tuple[bool, str]:
    return False, "not built"


def require(action: str, target: str, caller) -> None:
    raise PresenceRefused("presence check not built")
