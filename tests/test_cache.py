"""The web cache (kkj.web.common.cached): a stale value is served at once while it reloads in the background."""
import threading
from contextlib import contextmanager

from kkj.web import common


def test_stale_value_is_served_while_it_reloads(monkeypatch):
    calls, release = [], threading.Event()

    @contextmanager
    def fake_connect():
        yield None

    monkeypatch.setattr(common, "engine", lambda: type("E", (), {"connect": staticmethod(fake_connect)})())

    def slow(_conn):
        calls.append(1)
        if len(calls) > 1:
            release.wait(5)
        return len(calls)

    common.clear_cache()
    assert common.cached(slow, ttl=3600, stale_ok=True) == 1          # first load waits
    assert common.cached(slow, ttl=0, stale_ok=True) == 1             # stale: old value at once, reload started
    assert common.cached(slow, ttl=0, stale_ok=True) == 1             # still loading: no second reload
    release.set()
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(5)
    assert len(calls) == 2 and common.cached(slow, ttl=3600, stale_ok=True) == 2
    common.clear_cache()
