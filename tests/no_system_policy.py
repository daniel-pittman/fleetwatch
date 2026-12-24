"""Import this in any test module that builds a protected index.

The installed presence policy protects real groups on this machine, so a test that acts on a made-up index in one of
them would ask the person at the keyboard for a password. No environment variable can turn that policy off, by
design, so the tests point the loader at a file that does not exist.
"""
from pathlib import Path

from fleetwatch import policy

REAL = policy._system_path
policy._system_path = lambda: Path(__file__).resolve().parent / "no-such-policy.toml"
