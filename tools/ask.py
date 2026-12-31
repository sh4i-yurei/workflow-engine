#!/usr/bin/python3
"""Answer a question from files, with checked quotes, without the text in the caller's context."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import gatherer  # noqa: E402

SCRATCH = Path("/tmp")


def load_workers(repository=None, commit=None):
    return {"default": None, "fallback": None, "workers": {}}


def server_box(roots, out, command):
    return ["true"]


def kimi_box(run, roots):
    return []


def main(argv=None):
    return 1


if __name__ == "__main__":
    sys.exit(main())
