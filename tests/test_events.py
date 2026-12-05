"""The event stream (/api/events) that replaced the page's list, approvals and
badge polls (roadmap 1b, "Push instead of poll")."""
import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

from backend import api, events


async def _take(gen, n, timeout=2.0):
    out = []
    for _ in range(n):
        out.append(await asyncio.wait_for(gen.__anext__(), timeout))
    return out


def test_stream_sends_hello_then_each_topic_then_only_changes():
    value = {"n": 1}
    hub = events.EventHub({"a": lambda: value, "b": lambda: {"fixed": True}}, tick=0.01)

    async def scenario():
        gen = hub.stream(["a", "b"])
        hello, first = await _take(gen, 2)
        assert "event: hello" in hello
        assert "event: a\ndata: {\"n\":1}" in first
        assert "event: b\ndata: {\"fixed\":true}" in first
        hub._sources["a"] = lambda: {"n": 2}
        (update,) = await _take(gen, 1)
        assert update == 'event: a\ndata: {"n":2}\n\n'
        await gen.aclose()

    asyncio.run(scenario())
    assert hub.listeners() == 0


def test_equal_new_object_is_not_resent():
    hub = events.EventHub({"a": lambda: {"same": 1}}, tick=0.01, keepalive=0.2)

    async def scenario():
        gen = hub.stream(["a"])
        await _take(gen, 2)  # hello + first value
        (nxt,) = await _take(gen, 1)
        assert nxt.startswith(": keepalive"), "a fresh but equal dict is not news"
        await gen.aclose()

    asyncio.run(scenario())


def test_changes_on_other_topics_do_not_hold_back_the_keepalive():
    ticks = iter(range(10**6))
    hub = events.EventHub({"quiet": lambda: 1, "busy": lambda: next(ticks)},
                          tick=0.01, keepalive=0.3)

    async def scenario():
        busy = hub.stream(["busy"])  # keeps the producer publishing "busy"
        await _take(busy, 2)
        quiet = hub.stream(["quiet"])
        await _take(quiet, 2)
        started = time.monotonic()
        (nxt,) = await _take(quiet, 1, timeout=1.5)
        assert nxt.startswith(": keepalive")
        assert time.monotonic() - started < 0.6, "woken every tick, still on time"
        await quiet.aclose()
        await busy.aclose()

    asyncio.run(scenario())


def test_skip_sends_nothing_until_the_source_has_a_value():
    state = {"ready": False}
    hub = events.EventHub({"a": lambda: {"x": 1} if state["ready"] else events.SKIP}, tick=0.01)

    async def scenario():
        gen = hub.stream(["a"])
        (hello,) = await _take(gen, 1)
        assert "hello" in hello
        state["ready"] = True
        (first,) = await _take(gen, 1)
        assert first.startswith("event: a")
        await gen.aclose()

    asyncio.run(scenario())


def test_a_failing_source_does_not_stop_the_others(capsys):
    def boom():
        raise RuntimeError("nope")
    hub = events.EventHub({"bad": boom, "good": lambda: [1]}, tick=0.01)

    async def scenario():
        gen = hub.stream(["bad", "good"])
        _, first = await _take(gen, 2)
        assert "event: good" in first and "event: bad" not in first
        await gen.aclose()

    asyncio.run(scenario())
    assert "bad source failed" in capsys.readouterr().err


def test_values_json_cannot_encode_go_out_as_fastapi_sends_them():
    import datetime
    from pathlib import Path
    when = datetime.datetime(2026, 12, 5, 21, 0)
    hub = events.EventHub({"a": lambda: {"at": when, "p": Path("/x")}}, tick=0.01)

    async def scenario():
        gen = hub.stream(["a"])
        _, first = await _take(gen, 2)
        assert first == 'event: a\ndata: {"at":"2026-12-05T21:00:00","p":"/x"}\n\n'
        await gen.aclose()

    asyncio.run(scenario())


def test_close_ends_every_stream():
    hub = events.EventHub({"a": lambda: 1}, tick=0.01)

    async def scenario():
        gen = hub.stream(["a"])
        await _take(gen, 2)
        hub.close()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(gen.__anext__(), 2)

    asyncio.run(scenario())
    assert hub.listeners() == 0


def test_demand_reports_visibility_and_producer_forgets_values_when_unused():
    calls = []
    hub = events.EventHub({"a": lambda: len(calls)}, tick=0.01,
                          on_demand=lambda: calls.append(hub.demand()))
    assert hub.demand() is None

    async def scenario():
        hidden = hub.stream(["a"], visible=False)
        await _take(hidden, 2)
        assert hub.demand() == "hidden"
        shown = hub.stream(["a"], visible=True)
        await _take(shown, 2)
        assert hub.demand() == "visible"
        await shown.aclose()
        assert hub.demand() == "hidden"
        await hidden.aclose()
        assert hub.demand() is None

    asyncio.run(scenario())
    assert calls == ["hidden", "visible", "hidden", None]
    deadline = time.time() + 2
    while hub._thread is not None and time.time() < deadline:
        time.sleep(0.01)
    assert hub._thread is None, "the producer stops with the last stream"
    assert hub._values == {}, "and a later stream gets fresh reads"


# --- the sources in api.py ---

@pytest.fixture
def cache(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(api, "_sessions_cache", {"data": None, "ts": 0, "dir": None})
    monkeypatch.setattr(api, "_sessions_scan_lock", threading.Lock())
    return api._sessions_cache


def test_sessions_source_never_scans_on_the_producer_thread(cache, monkeypatch):
    asked = []
    monkeypatch.setattr(api, "_refresh_sessions_cache",
                        lambda background=False: asked.append(background))
    src = api._SessionsSource(show_hidden=True)
    assert src() is events.SKIP
    assert asked == [True], "a cold cache asks the background refresh"


def test_sessions_source_filters_hidden_titles_and_keeps_identity(cache, monkeypatch):
    monkeypatch.setattr(api, "_hidden_title_prefixes", lambda: ("You are Bosun",))
    data = {"sessions": [{"id": "a", "title": "work"}, {"id": "b", "title": "You are Bosun x"}]}
    cache.update(data=data, ts=time.time(), dir=str(api.SESSIONS_DIR))
    shown, everything = api._SessionsSource(False), api._SessionsSource(True)
    first = shown()
    assert [s["id"] for s in first["sessions"]] == ["a"]
    assert shown() is first, "unchanged cache, same object: the hub skips the encode"
    assert everything() is data


def test_approvals_source_rereads_when_the_folder_changes(monkeypatch, tmp_path):
    folder = tmp_path / "approvals"
    folder.mkdir()
    monkeypatch.setattr(api.tmux, "APPROVALS_DIR", folder)
    monkeypatch.setattr(api.tmux, "sweep_approvals", lambda ttl: 0)
    reads = []
    monkeypatch.setattr(api.tmux, "pending_approvals",
                        lambda: reads.append(1) or [{"request_id": f"r{len(reads)}"}])
    src = api._ApprovalsSource()
    first = src()
    assert src() is first and len(reads) == 1, "no change, no read"
    time.sleep(0.01)
    (folder / "new").write_text("x")
    second = src()
    assert len(reads) == 2 and second != first


def test_badge_source_reports_the_tile(monkeypatch):
    from backend.dock_badge import DockBadge
    badge, queued = DockBadge(), []
    monkeypatch.setattr("backend.dock_badge.badge", badge)
    assert api._badge_source() == {"native": False}
    badge.install(queued.append, lambda label: None)
    queued.pop()()  # the install clears the tile
    assert api._badge_source() == {"native": True, "label": ""}


# --- the session scan's pace ---

def test_scan_slows_while_only_hidden_pages_listen(monkeypatch):
    monkeypatch.setattr(api, "_sessions_last_poll", time.time() - 3600)
    hub = events.EventHub({}, tick=60)
    monkeypatch.setattr(api, "_events_hub", hub)
    assert api._sessions_idle()
    hub._listeners[1] = events._Listener(None, None, visible=False)
    assert not api._sessions_idle(), "an open stream keeps the scan running"
    assert api._sessions_scan_interval() == api._SESSIONS_HIDDEN_INTERVAL
    hub._listeners[2] = events._Listener(None, None, visible=True)
    assert api._sessions_scan_interval() == api._SESSIONS_BG_INTERVAL
    del hub._listeners[2]
    api._note_sessions_poll()  # a poll (a page without the stream) wants the fast pace
    assert api._sessions_scan_interval() == api._SESSIONS_BG_INTERVAL


# --- the route ---

def test_route_streams_without_gzip(monkeypatch):
    hub = events.EventHub({"sessions": lambda: {"sessions": []},
                           "approvals": lambda: {"approvals": []},
                           "badge": lambda: {"native": False}}, tick=0.01)
    hub.close()  # a closed hub ends the stream after hello, so the test can read it whole
    monkeypatch.setattr(api, "_events_hub", hub)
    client = TestClient(api.app, client=("127.0.0.1", 45678))
    r = client.get("/api/events?visible=false", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "content-encoding" not in r.headers
    assert "event: hello" in r.text
    assert '"topics": ["sessions", "approvals", "badge"]' in r.text


def test_route_picks_the_list_with_hidden_titles(monkeypatch):
    hub = events.EventHub({}, tick=0.01)
    hub.close()
    monkeypatch.setattr(api, "_events_hub", hub)
    client = TestClient(api.app, client=("127.0.0.1", 45678))
    r = client.get("/api/events?show_hidden=true")
    assert '"sessions_all"' in r.text


def test_route_needs_the_local_token(monkeypatch):
    hub = events.EventHub({}, tick=0.01)
    hub.close()
    monkeypatch.setattr(api, "_events_hub", hub)
    monkeypatch.setattr(api.auth, "read_local_token", lambda: "secret")
    client = TestClient(api.app, client=("127.0.0.1", 45678))
    assert client.get("/api/events").status_code == 401
    ok = client.get("/api/events", headers={"X-Local-Token": "secret"})
    assert ok.status_code == 200 and "event: hello" in ok.text
