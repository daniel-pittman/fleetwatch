"""External command boundary shared by command-using fleetwatch modules."""

import os
import subprocess


def run(argv, **kwargs):
    # Tests replace this seam to avoid creating and launching new executable files.
    return subprocess.run(argv, **kwargs)


def popen(argv, **kwargs):
    # Process contract tests keep this boundary real and reuse stable stand-ins.
    return subprocess.Popen(argv, **kwargs)


def execvp(program, argv):
    return os.execvp(program, argv)
