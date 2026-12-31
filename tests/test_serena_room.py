"""The laptop's places for running Serenas, with real locks in a throwaway folder."""

import os
import stat
import threading
import time

import pytest

from tools import serena_room as module


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "FOLDER", tmp_path / "room")
    monkeypatch.setattr(module, "WAIT", 0.5)
    return tmp_path / "room"


def never():
    return False


def test_180_the_numbers():
    assert (module.kind(499), module.kind(500)) == ("ordinary", "large")
    assert (module.WAIT, module.KEEP) == (0.5, 30)  # the fixture shortens the wait
    assert (module.PLACES, module.MEMORY) == ({"large": 1, "ordinary": 4}, {"large": 6144, "ordinary": 1024})


def test_181_places_run_out_and_come_back(folder):
    held = [module.take("ordinary", never) for _ in range(4)]
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert {stat.S_IMODE(f.stat().st_mode) for f in folder.iterdir()} == {0o600}
    assert isinstance(large := module.take("large", never), int)  # sizes don't take each other's places
    began = time.monotonic()
    with pytest.raises(module.Full, match="^all 4 of the laptop's places for a Serena on a checkout of this size stayed in use for 0.5 seconds. Try again later, or search the text instead$"):
        module.take("ordinary", never)
    assert 0.5 <= time.monotonic() - began < 2
    with pytest.raises(module.Full, match="^the one of the laptop's places"):
        module.take("large", never)
    assert (module.wanted("ordinary"), module.wanted("large")) == (False, False)  # who gave up waits no longer
    os.close(held[2])
    held[2] = module.take("ordinary", never)
    for fd in [*held, large]:
        os.close(fd)


def test_182_one_who_waits_is_seen_and_gets_the_place(monkeypatch):
    monkeypatch.setattr(module, "WAIT", 10)
    place, got = module.take("large", never), []
    waits = threading.Thread(target=lambda: got.append(module.take("large", never)))
    waits.start()
    ends = time.monotonic() + 5
    while not module.wanted("large"):
        assert time.monotonic() < ends
        time.sleep(0.01)
    assert not module.wanted("ordinary")
    os.close(place)
    waits.join(5)
    assert isinstance(got[0], int) and not module.wanted("large")
    os.close(got[0])


def test_183_giving_up(monkeypatch):
    place, asked = module.take("large", never), []
    assert module.take("large", lambda: asked.append(1) or len(asked) > 2) is None
    assert not module.wanted("large")
    os.close(place)
    assert module.take("large", lambda: True) is None  # even when there is room


def test_184_two_that_look_at_once_do_not_see_each_other():
    looks = module.lock("large-wanted", module.fcntl.LOCK_SH)
    assert not module.wanted("large")
    os.close(looks)


def test_185_one_leaves_at_a_time():
    asks = module.lock("ordinary-wanted")
    began = time.monotonic()
    with module.leaving("ordinary") as first, module.leaving("ordinary") as second, module.leaving("large") as other:
        assert (first, second, other) == (True, False, True)
    assert 0.9 < time.monotonic() - began < 2  # it holds the others back while somebody still waits
    os.close(asks)
    began = time.monotonic()
    with module.leaving("ordinary") as again:
        assert again
    assert time.monotonic() - began < 0.5
