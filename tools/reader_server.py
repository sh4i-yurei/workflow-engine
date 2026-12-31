#!/usr/bin/python3
"""The reading server: all that a reader worker can reach."""

SEARCH_SECONDS = 30
CAP = 24_000
TOOLS = [{"name": "", "description": ""}]


class Reader:
    def __init__(self, config):
        from pathlib import Path

        self.out = Path(config["out"])
        self.searches = {}

    def call(self, name, arguments):
        return "", False

    def serve(self, lines, out):
        pass


def main(argv):
    return 1
