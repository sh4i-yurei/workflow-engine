"""The browser helper's gate: the only way out of its sandbox, to the named sites alone."""

import collections

Site = collections.namedtuple("Site", "scheme host port")
CONNECT_SECONDS = 10


def parse_site(text):
    return None


def parse_sites(texts):
    return []


def allowed_address(address, own):
    return None


def own_networks(run=None):
    return []


class Gate:
    def __init__(self, path, sites, own, note, resolve=None, connect=None, clock=None):
        pass

    def start(self):
        pass

    def close(self):
        pass
