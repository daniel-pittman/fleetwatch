"""fleetwatch: one screen of every Claude session and what it needs from you."""
from importlib import metadata as _metadata

# Read once, at import: a board left open across an upgrade keeps showing the version it is running,
# which is what tells the user a restart would pick up a newer one.
try:
    __version__ = _metadata.version("fleetwatch")
except _metadata.PackageNotFoundError:      # run from a source tree that was never installed
    __version__ = "unknown"
