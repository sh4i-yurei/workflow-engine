"""The browser helper's server: all that its session can reach."""

import subprocess

from tools import site_gate

ALLOWED = ()
FORWARDER = ""


def box_command(installed, sock, forwarder, program=None):
    return ["bwrap", "-I", "/forward.py"]


def main(argv, lines=None, out=None):
    return 0
