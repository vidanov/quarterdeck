"""Server-sent events: one stream per page for the session list, the held tool
calls and the Dock badge (roadmap 1b, "Push instead of poll").

The page used to ask for each of these on its own timer: the list every 2 to
8 s, approvals every 2 to 8 s, the badge every 5 s, and every 10 s each while
the window was hidden. Each request is a thread-pool hop, a JSON encode and a
gzip pass, mostly to learn that nothing changed.

Now one producer thread reads the sources every TICK seconds and keeps the
last encoded value of each topic. A stream only sends a topic when that value
changed, so ten open pages cost the same reads as one, and a stream never
touches the disk or tmux itself. The producer runs only while a stream is
open, and drops its values when the last one closes, so a page that connects
later never receives a snapshot from minutes ago.

Each stream says whether its page is visible. `demand()` reports that to the
session scan, which slows down while every listening page is hidden.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import sys
import threading
import time
from typing import Any, Callable, Iterable

TICK = 0.5          # seconds between source reads while a stream is open
KEEPALIVE = 15.0    # a comment line this often, so a dead stream is noticed

# A source returns SKIP when it has nothing to say yet (a cold cache): the
# topic keeps its last value and nothing is sent.
SKIP = object()


def _encode_other(obj):
    """What FastAPI would send for a value json cannot encode (a datetime, a
    Path). The routes go through FastAPI's encoder; a topic that raised here
    instead would never be sent while the page's polls wait on the stream."""
    try:
        from fastapi.encoders import jsonable_encoder
        return jsonable_encoder(obj)
    except Exception:
        return str(obj)


class _Listener:
    __slots__ = ("loop", "event", "visible")

    def __init__(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event, visible: bool):
        self.loop, self.event, self.visible = loop, event, visible


class EventHub:
    def __init__(self, sources: dict[str, Callable[[], Any]], tick: float = TICK,
                 keepalive: float = KEEPALIVE,
                 on_demand: Callable[[], None] | None = None) -> None:
        self._sources = dict(sources)
        self._tick = tick
        self._keepalive = keepalive
        self._on_demand = on_demand
        self._lock = threading.Lock()
        self._values: dict[str, tuple[int, str]] = {}   # topic -> (version, json)
        self._raw: dict[str, Any] = {}                  # topic -> last source value
        self._versions = itertools.count(1)
        self._listeners: dict[int, _Listener] = {}
        self._ids = itertools.count(1)
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._closed = False
        self._reported: set[str] = set()
        # Changes when the backend restarts, so a page can tell a reconnect to
        # the same process from one to a new process (whose Dock tile was reset).
        self.boot = f"{os.getpid()}-{int(time.time())}"

    # --- listeners ---

    def demand(self) -> str | None:
        """"visible" if any open stream's page is visible, "hidden" if streams
        are open but every page is hidden, None when no stream is open."""
        with self._lock:
            if not self._listeners:
                return None
            return "visible" if any(l.visible for l in self._listeners.values()) else "hidden"

    def listeners(self) -> int:
        with self._lock:
            return len(self._listeners)

    def _add(self, listener: _Listener) -> int:
        with self._lock:
            key = next(self._ids)
            self._listeners[key] = listener
            if self._thread is None and not self._closed:
                self._thread = threading.Thread(target=self._run, daemon=True,
                                                name="events-producer")
                self._thread.start()
        self._wake.set()
        self._demand_changed()
        return key

    def _remove(self, key: int) -> None:
        with self._lock:
            self._listeners.pop(key, None)
        self._demand_changed()

    def _demand_changed(self) -> None:
        if self._on_demand is not None:
            try:
                self._on_demand()
            except Exception as exc:  # never let a hook break a stream
                self._report(f"on_demand: {exc!r}")

    def close(self) -> None:
        """End every stream. Server shutdown waits for open responses, and an
        event stream never finishes by itself."""
        with self._lock:
            self._closed = True
        self._wake.set()
        self._notify()

    # --- producer ---

    def _report(self, key: str) -> None:
        if key not in self._reported:
            self._reported.add(key)
            print(f"[deck] events: {key}", file=sys.stderr)

    def _run(self) -> None:
        while True:
            with self._lock:
                if self._closed or not self._listeners:
                    # Values are dropped with the thread: the next stream gets
                    # fresh reads, not whatever was true when this one stopped.
                    self._thread = None
                    self._values.clear()
                    self._raw.clear()
                    return
            if self.produce():
                self._notify()
            self._wake.wait(self._tick)
            self._wake.clear()

    def produce(self) -> bool:
        """Read every source once. True when any topic changed."""
        changed = False
        for topic, source in self._sources.items():
            try:
                value = source()
            except Exception as exc:
                self._report(f"{topic} source failed: {type(exc).__name__}: {exc}")
                continue
            # Sources hand back the same object while nothing moved, which
            # skips the encode; an equal new object is caught by the text test.
            if value is SKIP or (topic in self._raw and value is self._raw[topic]):
                continue
            self._raw[topic] = value
            text = json.dumps(value, separators=(",", ":"), default=_encode_other)
            with self._lock:
                old = self._values.get(topic)
                if old is not None and old[1] == text:
                    continue
                self._values[topic] = (next(self._versions), text)
            changed = True
        return changed

    def _notify(self) -> None:
        with self._lock:
            listeners = list(self._listeners.values())
        for l in listeners:
            try:
                l.loop.call_soon_threadsafe(l.event.set)
            except RuntimeError:
                pass  # that stream's loop is gone; its finally removes it

    # --- streams ---

    async def stream(self, topics: Iterable[str], visible: bool = True):
        """Async generator of SSE text for one page.

        Sends `hello` first, then each topic whenever its value changes, and a
        comment every `keepalive` seconds. Ends when the hub closes or the
        client goes away (Starlette cancels the generator).
        """
        topics = tuple(topics)
        event = asyncio.Event()
        loop = asyncio.get_running_loop()
        key = self._add(_Listener(loop, event, visible))
        sent: dict[str, int] = {}
        try:
            hello = json.dumps({"boot": self.boot, "topics": list(topics)})
            yield f"retry: 3000\nevent: hello\ndata: {hello}\n\n"
            last_write = loop.time()
            while True:
                event.clear()  # before the read: a change after it sets it again
                with self._lock:
                    if self._closed:
                        return
                    fresh = [(t, self._values[t]) for t in topics
                             if t in self._values and sent.get(t) != self._values[t][0]]
                if fresh:
                    for t, (version, _) in fresh:
                        sent[t] = version
                    yield "".join(f"event: {t}\ndata: {text}\n\n" for t, (_, text) in fresh)
                    last_write = loop.time()
                # Counted from the last write, not from the last wake: a change
                # to a topic this stream does not carry wakes it too, and a
                # fresh 15 s on each wake starved the keepalive, so the page
                # took the quiet stream for dead every 40 s.
                quiet = self._keepalive - (loop.time() - last_write)
                if quiet <= 0:
                    yield ": keepalive\n\n"
                    last_write = loop.time()
                    continue
                try:
                    await asyncio.wait_for(event.wait(), quiet)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._remove(key)


def close_on_server_exit(hub: EventHub) -> None:
    """Close `hub` when the server is asked to stop by SIGINT or SIGTERM.

    uvicorn's graceful shutdown waits for every open response before it lets
    the app go, and an event stream never ends by itself: a `--reload` restart
    or a Ctrl+C in dev hung on "Waiting for connections to close". uvicorn has
    already installed its signal handlers when it imports the app, so the
    handlers in place are wrapped: close the hub, then do what they did. The
    app bundle imports the app on a thread, where signals cannot be set and
    uvicorn installs none; app.py closes the hub itself before `should_exit`.
    """
    import signal

    if threading.current_thread() is not threading.main_thread():
        return

    def closer(previous):
        def handler(signum, frame):
            # On a thread: a signal handler runs on the event loop's thread,
            # which may hold the hub's lock at that moment.
            threading.Thread(target=hub.close, daemon=True, name="events-close").start()
            if callable(previous):
                return previous(signum, frame)
            if previous == signal.SIG_DFL and signum == signal.SIGINT:
                raise KeyboardInterrupt
            if previous == signal.SIG_DFL:
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)
        return handler

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous = signal.getsignal(signum)
            if previous == signal.SIG_IGN or previous is None:
                continue  # ignored or set outside Python: leave it alone
            signal.signal(signum, closer(previous))
        except (ValueError, OSError):  # pragma: no cover - not the main thread
            pass
